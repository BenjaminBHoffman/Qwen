"""What Qwen is using, for the orb's strands: marked where the work happens, listed in the summary (decision 32)."""

from __future__ import annotations

import json
import threading
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, FakeWorkspace, TempHome, call

from qwenbot.activity import BUILTIN, Activity
from qwenbot.agents import brain as brain_module
from qwenbot.agents.lookup import Lookup
from qwenbot.agents.orchestrator import Orchestrator
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.util import net
from qwenbot.util.procs import Done
from qwenbot.work.events import EventFeed
from qwenbot.work.gate import Gate
from qwenbot.work.store import Store

DESIGN = "# Design\n" + "A small tool that greets people by name, with tests for each greeting. " * 5
PLAN = json.dumps({"milestones": [{"title": "Greet", "goal": "Write greet.py.",
                                   "acceptance": {"command": "pytest -q", "description": "tests pass"}}]})


class ActivityTests(unittest.TestCase):
    def test_in_use_while_running_then_for_a_few_seconds_after(self):
        now = [100.0]
        activity = Activity(clock=lambda: now[0], linger=3.0)
        with activity.using("web"):
            self.assertEqual(activity.active(), {"web"})
        now[0] += 2.0
        self.assertEqual(activity.active(), {"web"})  # a quick lookup still shows
        now[0] += 1.5
        self.assertEqual(activity.active(), set())
        activity.pulse("memory")
        self.assertEqual(activity.active(), {"memory"})

    def test_the_listing_has_the_builtins_then_each_plugin(self):
        activity = Activity()
        activity.pulse("coding")
        listed = activity.listing([("plugin:notes", "notes")])
        self.assertEqual([item["id"] for item in listed], [key for key, _ in BUILTIN] + ["plugin:notes"])
        self.assertEqual([item["id"] for item in listed if item["active"]], ["coding"])


class MarkedWhereTheWorkHappensTests(TempHome):
    def test_lookups_light_web_search(self):
        activity, seen = Activity(), []

        def get(url, *, timeout):
            seen.append(activity.active())
            return 200, "application/json", b"{}"

        lookup = Lookup("x", get=get, is_public=lambda url: True)
        lookup.activity = activity
        lookup.scores(league="nfl")
        self.assertEqual(seen, [{"web"}])

    def test_brain_tools_light_their_capability(self):
        self.assertEqual(brain_module._capability("mcp__notes__search"), "plugin:notes")
        self.assertEqual(brain_module._capability("add_rule"), "memory")
        self.assertEqual(brain_module._capability("run_on_mac"), "mac")
        self.assertEqual(brain_module._capability("web_search"), "")  # the lookup marks itself
        activity, seen = Activity(), []
        plugins = SimpleNamespace(has=lambda name: True, call=lambda name, args: seen.append(activity.active()) or "ok",
                                  tools_for_brain=lambda: [])
        brain = SimpleNamespace(plugins=plugins, activity=activity)
        brain_module.Brain._run_tool(brain, SimpleNamespace(error=None, name="mcp__notes__search", arguments={}))
        self.assertEqual(seen, [{"plugin:notes"}])

    def test_a_project_lights_orchestration_then_coding(self):
        activity, store, events = Activity(linger=0.0), Store(self.home.db), EventFeed()
        seen: list[tuple[str, set[str]]] = []

        class Watching(FakeClient):
            def chat(self, role, messages, **options):
                seen.append((role, activity.active()))
                return super().chat(role, messages, **options)

        client = Watching({"orchestrator": [DESIGN, PLAN, json.dumps({"verdict": "accept", "feedback": "ok"}),
                                            "Done."],
                           "coder": [call("done", summary="ok", complete=True)]})
        orchestrator = Orchestrator(client, store, Gate(store, events, lambda: "each_time"), events,
                                    activity=activity)
        workspace = FakeWorkspace()
        workspace.commands = {"pytest": (0, "1 passed"), "git rev-parse": (0, "abc")}
        project = store.create_project("Greeter", "Greets people.")
        self.assertEqual(orchestrator.run(project.id, workspace, stop=threading.Event()), "done")
        self.assertIn(("orchestrator", {"orchestration"}), seen)
        self.assertIn(("coder", {"coding"}), seen)


class SummaryTests(TempHome):
    def test_the_summary_lists_every_capability_with_whats_in_use(self):
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.settings.port = 0
        core.plugins.add("notes", "notes-server --stdio")
        core.activity.pulse("web")
        token = self.home.new_token()
        server = api.build(core)
        server.start()
        try:
            summary = net.request("GET", f"http://127.0.0.1:{server.port}/api/summary", timeout=5,
                                  headers={"X-Qwen-Token": token}).json()
        finally:
            server.stop()
        listed = {item["id"]: item for item in summary["capabilities"]}
        self.assertEqual(listed["plugin:notes"], {"id": "plugin:notes", "name": "notes", "active": False})
        self.assertTrue(listed["web"]["active"])
        self.assertEqual(listed["coding"]["name"], "Coding")


if __name__ == "__main__":
    unittest.main()
