"""Live mode (decision 55): NVIDIA's VoiceChat, through speech voice-chat, holds the conversation and asks Qwen's
brain through two MCP tools, the way GPT-Live's voice model delegates to a backend model."""

from __future__ import annotations

import io
import json
import threading
import time
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome

from qwenbot.live import LiveMode, ascii_text
from qwenbot.live_tools import ANSWER_LIMIT, serve
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.settings import Settings, SettingsError, render
from qwenbot.util.procs import Done


class Process:
    def __init__(self, argv, **options):
        self.argv, self.options, self.code, self.pid = argv, options, None, 4242
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


def wait_until(test, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not test() and time.monotonic() < deadline:
        time.sleep(0.01)
    return test()


class LiveModeTests(TempHome):
    def make(self, *, help_text="  --mcp-config  Provider-neutral JSON ...", installed=True, busy=lambda: False):
        self.settings = Settings()
        self.launched: list[Process] = []
        self.helped = 0

        def popen(argv, **options):
            process = Process(argv, **options)
            self.launched.append(process)
            return process

        def run(argv, **options):
            self.helped += 1
            return SimpleNamespace(stdout=help_text, stderr="", returncode=0)

        return LiveMode(self.home, lambda: self.settings,
                        persona=lambda: ("Jarvis", "Ben", "You are formal and dry. You never gush."),
                        busy=busy, qwenbot="/venv/bin/qwenbot", popen=popen, run=run,
                        find=lambda name: f"/opt/homebrew/bin/{name}" if installed else None)

    def test_it_says_what_is_missing_and_checks_speech_swift_once(self):
        self.assertIn("brew install speech", self.make(installed=False).ready())
        old = self.make(help_text="usage: speech voice-chat [--model M]")
        self.assertIn("brew upgrade speech", old.ready())
        live = self.make()
        self.assertEqual((live.ready(), live.ready(), self.helped), ("", "", 1))

    def test_it_starts_once_qwen_has_finished_speaking_with_its_prompt_and_tools(self):
        speaking = [True]
        live = self.make(busy=lambda: speaking[0])
        self.assertIn("as soon as this is said", live.start())
        time.sleep(0.8)
        self.assertEqual(self.launched, [])  # Qwen's "okay, going live" is still playing
        speaking[0] = False
        self.assertTrue(wait_until(live.active))
        argv = self.launched[0].argv
        self.assertEqual(argv[:3], ["/opt/homebrew/bin/speech", "voice-chat", "--plain"])
        prompt = argv[argv.index("--system-prompt") + 1]
        self.assertTrue(prompt.isascii())
        self.assertIn("You are Jarvis, Ben's assistant", prompt)
        self.assertIn("You are formal and dry.", prompt)
        self.assertIn("call ask_qwen", prompt)
        self.assertIn("call end_call", prompt)
        config = json.loads(open(argv[argv.index("--mcp-config") + 1]).read())
        server = config["servers"]["qwen"]
        self.assertEqual((server["command"], server["args"], server["enabledTools"]),
                         ("/venv/bin/qwenbot", ["live-tools"], ["ask_qwen", "end_call"]))
        self.assertEqual(server["env"]["QWEN_HOME"], str(self.home.root))  # VoiceChat passes on little else
        self.assertEqual(live.start(), "Live mode is already on.")
        self.assertTrue(live.stop())
        self.assertTrue(self.launched[0].terminated)
        self.assertFalse(live.active())

    def test_stopped_while_waiting_it_never_starts(self):
        speaking = [True]
        live = self.make(busy=lambda: speaking[0])
        live.start()
        live.stop()
        speaking[0] = False
        time.sleep(0.9)
        self.assertEqual(self.launched, [])

    def test_a_crash_is_told_and_your_own_tool_file_is_used_as_is(self):
        self.settings_file = self.home.config / "mine.json"
        live = self.make()
        self.settings.live.mcp_config = str(self.settings_file)
        live.start()
        self.assertTrue(wait_until(lambda: bool(self.launched)))
        argv = self.launched[0].argv
        self.assertEqual(argv[argv.index("--mcp-config") + 1], str(self.settings_file))
        self.launched[0].code = 1
        self.assertTrue(wait_until(lambda: not live.active() and "exit 1" in live.last_problem, 4))


class ToolServerTests(unittest.TestCase):
    def talk(self, *messages, ask=lambda text: "It's 44\u00b0 and cloudy \u2014 rain later.", end=lambda: "ok"):
        source = io.BytesIO("".join(json.dumps(m) + "\n" for m in messages).encode())
        sink = io.BytesIO()
        serve(None, read=source, write=sink, ask=ask, end=end)
        return [json.loads(line) for line in sink.getvalue().decode().splitlines()]

    def test_the_two_tools_answer_in_ascii_and_notifications_get_no_reply(self):
        ended = []
        replies = self.talk(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "ask_qwen", "arguments": {"request": "what's the weather"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "end_call", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "rm_rf", "arguments": {}}},
            end=lambda: ended.append(True) or "")
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["ask_qwen", "end_call"])
        answer = replies[2]["result"]["content"][0]["text"]
        self.assertEqual(answer, "It's 44 degrees and cloudy - rain later.")
        self.assertEqual(ended, [True])
        self.assertIn("error", replies[4])

    def test_a_long_answer_is_cut_and_a_failure_is_said_plainly(self):
        long = self.talk({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "ask_qwen", "arguments": {"request": "tell me everything"}}},
                         ask=lambda text: "word " * 400)
        self.assertLessEqual(len(long[0]["result"]["content"][0]["text"]), ANSWER_LIMIT + 3)

        def down(text):
            raise OSError("connection refused")

        failed = self.talk({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "ask_qwen", "arguments": {"request": "hi"}}}, ask=down)
        self.assertTrue(failed[0]["result"]["isError"])


class CoreLiveTests(TempHome):
    def core(self):
        return Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)

    def test_the_brain_tool_and_the_stream_see_it(self):
        core = self.core()
        core.live._find = lambda name: None  # speech-swift isn't on this machine
        self.assertIn("brew install speech", core.brain._tool_live_mode(on=True))
        self.assertFalse(core.live_active())
        self.assertEqual(core.set_live(False), "Live mode isn't on.")
        self.assertIn(("POST", "/api/live"), [(m, p) for m, p, _ in __import__(
            "qwenbot.server.api", fromlist=["Api"]).Api(core).routes()])

    def test_what_it_delegates_is_a_spoken_turn_for_the_brain(self):
        core = self.core()
        seen = []
        core.reply = lambda text, **options: seen.append((text, options)) or "Sunny."
        self.assertEqual(core.live_ask("what's the weather"), "Sunny.")
        self.assertEqual(seen, [("what's the weather", {"spoken": True})])


class SettingTests(unittest.TestCase):
    def test_defaults_render_and_ranges(self):
        settings = Settings()
        self.assertEqual(settings.live.command, "speech")
        self.assertIn("VoiceChat-11B", settings.live.model)
        text = render(settings)
        self.assertIn("live:", text)
        self.assertIn("tool_timeout_seconds: 45", text)
        settings.live.max_minutes = 0
        with self.assertRaises(SettingsError):
            settings.check()

    def test_ascii_text(self):
        self.assertEqual(ascii_text("Caf\u00e9 \u201cnoir\u201d \u2026 ok", limit=0), 'Cafe "noir" ... ok')
        self.assertEqual(ascii_text("one two three four", limit=9), "one two...")


if __name__ == "__main__":
    unittest.main()
