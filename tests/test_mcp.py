"""MCP servers as capabilities (Q-PLUG3): phase Q8. Against tests/fake_mcp.py, a stand-in server run with this Python,
speaking the current revision (2026-07-28) or an older one (2025-11-25)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest import mock

from assistant.core.gate import Rule
from assistant.core.mcp import LEGACY, MODERN, MCPError, Server
from assistant.core.notify import Notifier
from assistant.core.plugin import Confirm, Reply
from assistant.core.services import start
from assistant.voice.assistant import Assistant
from tests.helpers import TempDirTestCase, make_home

FAKE = Path(__file__).with_name("fake_mcp.py")


class ClientTests(TempDirTestCase):
    def server(self, mode: str, **options: Any) -> Server:
        self.requests = self.tmp / "requests.jsonl"
        server = Server("notes", [sys.executable, str(FAKE), mode, str(self.requests)], timeout=10,
                        log_file=self.tmp / "logs" / "mcp-notes.log", **options)
        self.addCleanup(server.close)
        return server

    def asked(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.requests.read_text(encoding="utf-8").splitlines()]

    def test_a_current_server_is_probed_and_every_request_carries_the_version(self) -> None:
        server = self.server("modern")
        self.assertEqual([(tool.name, tool.read_only) for tool in server.tools()],
                         [("read_note", True), ("write_note", False), ("fail", False), ("env", True)], "both pages")
        self.assertEqual(server.version, MODERN)
        self.assertEqual(server.call("read_note", {"title": "groceries"}), "eggs, milk, coffee")
        self.assertEqual([message["method"] for message in self.asked()],
                         ["server/discover", "tools/list", "tools/list", "tools/call"], "no initialize")
        for message in self.asked():
            meta = message["params"]["_meta"]
            self.assertEqual(meta["io.modelcontextprotocol/protocolVersion"], MODERN)
            self.assertEqual(meta["io.modelcontextprotocol/clientCapabilities"], {})

    def test_an_older_server_gets_the_initialize_handshake(self) -> None:
        server = self.server("legacy")
        self.assertEqual(len(server.tools()), 4)
        self.assertEqual(server.version, LEGACY)
        asked = self.asked()
        self.assertEqual([message.get("method") for message in asked[:2]], ["server/discover", "initialize"])
        self.assertIn({"jsonrpc": "2.0", "method": "notifications/initialized"}, asked)
        lists = [message for message in asked if message.get("method") == "tools/list"]
        self.assertNotIn("_meta", lists[0]["params"], "no _meta for an older server")
        self.assertTrue(any(message.get("id") == "server-1" and "result" in message for message in asked),
                        "its ping was answered")
        lines = server.call("write_note", {"title": "x", "body": "y"}).splitlines()
        self.assertEqual(lines, ['wrote {"body": "y", "title": "x"}', "[image from notes, not shown]"])

    def test_a_server_that_says_nothing_to_the_probe_is_an_older_one(self) -> None:
        with mock.patch("assistant.core.mcp.PROBE_SECONDS", 0.5):
            server = self.server("silent")
            server.tools()
        self.assertEqual(server.version, LEGACY)

    def test_a_server_of_a_later_version_is_refused_plainly(self) -> None:
        with self.assertRaisesRegex(MCPError, "speaks MCP 2027-03-01"):
            self.server("future").tools()

    def test_a_failing_tool_a_stopped_server_and_one_that_cant_start(self) -> None:
        server = self.server("modern")
        with self.assertRaisesRegex(MCPError, "fail failed: the disk is full"):
            server.call("fail", {})
        server._process.kill()
        server._process.wait()
        self.assertEqual(server.call("read_note", {"title": "groceries"}), "eggs, milk, coffee", "started again")
        with self.assertRaisesRegex(MCPError, "couldn't start"):
            Server("gone", [str(self.tmp / "no-such-server")], timeout=5).tools()

    def test_a_server_sees_only_the_environment_it_was_given(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-not-for-servers"}):
            server = self.server("modern", env={"NOTES_DIR": "/tmp"})
            names = server.call("env", {}).split()
        self.assertIn("NOTES_DIR", names)
        self.assertNotIn("OPENAI_API_KEY", names)


class CapabilityTests(TempDirTestCase):
    def start(self, trusted: str = "[]", gate: str = "") -> Any:
        self.requests = self.tmp / "requests.jsonl"
        command = json.dumps([sys.executable, str(FAKE), "modern", str(self.requests)])
        home = make_home(self.tmp, f"plugins: [mcp]\nnotify:\n  desktop: false\n{gate}")
        (home.config / "mcp.yaml").write_text(f"servers:\n  notes:\n    command: {command}\n    trusted: {trusted}\n",
                                              encoding="utf-8")
        self.services = start(home, backends={}, notifier=Notifier(desktop=False))
        plugin = next(plugin for plugin in self.services.plugins if plugin.name == "mcp")
        self.addCleanup(lambda: [server.close() for server in plugin._servers.values()])
        return plugin

    def test_reading_tools_are_lookups_that_never_ask_and_acting_ones_always_ask(self) -> None:
        plugin = self.start()
        actions = {action.id: action for action in plugin.actions()}
        self.assertEqual(set(actions), {"notes_read_note", "notes_write_note", "notes_fail", "notes_env"})
        self.assertEqual((actions["notes_read_note"].lookup, actions["notes_write_note"].lookup), (True, False))
        self.assertIn("the note's title", actions["notes_read_note"].description)
        self.assertEqual(actions["notes_read_note"].run({"title": "groceries"}).show, "eggs, milk, coffee")
        asked = actions["notes_write_note"].run({"title": "todo", "body": "call Sam", "pinned": "yes", "copies": "2"})
        assert isinstance(asked, Confirm)
        self.assertIn("because it's another program's tool (notes/write_note)", asked.question)
        done = asked.run()
        wrote = 'wrote {"body": "call Sam", "copies": 2, "pinned": true, "title": "todo"}'
        self.assertTrue(done.show.startswith(wrote), "the brain's words, as the tool's own types")
        names = {tool.name for tool in Assistant(self.services)._tools()[0]}
        self.assertTrue({"mcp__notes_read_note", "mcp__notes_write_note"} <= names, "the brain can use them")

    def test_a_trusted_tool_acts_on_its_own_and_the_owners_rules_still_hold(self) -> None:
        plugin = self.start(trusted="[write_note]")
        actions = {action.id: action for action in plugin.actions()}
        done = actions["notes_write_note"].run({"title": "todo", "body": "call Sam"})
        assert isinstance(done, Reply)
        self.assertTrue(done.say.startswith("Done: notes's write_note") or done.say.startswith("Done: notes"))
        self.services.gate.rules.add(Rule("mcp.read"))
        self.assertIn("check with you first", actions["notes_read_note"].run({"title": "groceries"}).say)

    def test_a_denied_kind_is_refused_and_a_broken_server_is_named_in_its_check(self) -> None:
        plugin = self.start(gate="gate:\n  deny: [web.purchase, mcp.call]\n")
        actions = {action.id: action for action in plugin.actions()}
        refused = actions["notes_write_note"].run({"title": "todo", "body": "x"})
        self.assertIn("I'm not allowed to do that", refused.say)
        self.assertEqual(plugin.doctor()[0].detail, f"4 tools, MCP {MODERN}")
        (Path(plugin.path)).write_text("servers:\n  gone:\n    command: [/no/such/server]\n", encoding="utf-8")
        plugin._servers.clear()
        self.assertEqual(plugin.actions(), [], "left out, never an exception")
        check = plugin.doctor()[0]
        self.assertEqual((check.name, check.ok), ("MCP server gone", False))
        self.assertIn("couldn't start", check.detail)
