"""The owner's rules: kept, followed in the conversation and in projects, and managed from the app's Rules tab."""

from __future__ import annotations

import json
import threading

from fakes import FakeClient, FakeServer, FakeWorkspace, TempHome, call

from qwenbot.agents.orchestrator import Orchestrator
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.rules import Facts, RuleError, Rules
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


class RuleStoreTests(TempHome):
    def setUp(self):
        super().setUp()
        self.rules = Rules(self.home.rules_file)

    def test_rules_are_kept_by_scope_and_survive_reopening(self):
        self.rules.add("Never use emoji.", "conversation")
        self.rules.add("Write projects in TypeScript.", "projects")
        self.rules.add("Call me Ben.")
        again = Rules(self.home.rules_file)
        self.assertEqual(again.texts("conversation"), ["Never use emoji.", "Call me Ben."])
        self.assertEqual(again.texts("projects"), ["Write projects in TypeScript.", "Call me Ben."])

    def test_bad_or_repeated_rules_are_refused_with_a_reason(self):
        self.rules.add("Never use emoji.")
        with self.assertRaisesRegex(RuleError, "already saved"):
            self.rules.add("  never   use EMOJI. ")
        with self.assertRaisesRegex(RuleError, "3 to 300"):
            self.rules.add("no")
        with self.assertRaisesRegex(RuleError, "conversation, projects, or everything"):
            self.rules.add("Speak slowly.", "sometimes")

    def test_a_rule_is_removed_by_its_id_or_by_words_from_it(self):
        emoji = self.rules.add("Never use emoji.")
        self.rules.add("Write projects in TypeScript.", "projects")
        self.assertEqual(self.rules.remove("the rule about emoji").id, emoji.id)
        self.assertEqual(self.rules.remove(self.rules.list()[0].id).text, "Write projects in TypeScript.")
        with self.assertRaisesRegex(RuleError, "No saved rule matches"):
            self.rules.remove("weather")

    def test_facts_are_remembered_and_forgotten(self):
        facts = Facts(self.home.memory_file)
        facts.add("My sister is Ana.")
        facts.add("I live in Kennett Square.")
        self.assertTrue(facts.forget("my sister is ana."))
        self.assertEqual(facts.list(), ["I live in Kennett Square."])
        self.assertFalse(facts.forget("nothing like this"))


class BrainRuleTests(TempHome):
    def make_core(self, script):
        core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def test_a_rule_said_once_is_saved_and_followed_every_turn_after(self):
        core = self.make_core({"brain": [call("add_rule", rule="Never use emoji.", applies_to="conversation"),
                                         "Got it, no emoji from now on.", "Hello Ben."]})
        list(core.brain.converse_stream("from now on, never use emoji", spoken=True))
        saved = core.rules.list()
        self.assertEqual([(r.text, r.applies_to, r.source) for r in saved],
                         [("Never use emoji.", "conversation", "voice")])
        list(core.brain.converse_stream("hello", spoken=False))
        system = core.client.calls[-1][1][0]["content"]
        rules_at, data_at = system.index("The owner's rules."), system.index("<data>\nNow:")  # the block itself
        self.assertLess(rules_at, data_at)  # instructions, not data
        self.assertIn("1. Never use emoji.", system[rules_at:data_at])

    def test_project_rules_stay_out_of_the_conversation(self):
        core = self.make_core({"brain": ["Hi."]})
        core.rules.add("Write projects in TypeScript.", "projects")
        list(core.brain.converse_stream("hi"))
        self.assertNotIn("TypeScript", core.client.calls[-1][1][0]["content"])

    def test_rules_are_listed_and_removed_by_the_brain(self):
        core = self.make_core({"brain": [call("list_rules"), "You have one rule.",
                                         call("remove_rule", rule="emoji"), "Removed it."]})
        core.rules.add("Never use emoji.")
        list(core.brain.converse_stream("what are my rules"))
        listed = [m["content"] for m in core.brain._history[-1] if m["role"] == "tool"]
        self.assertIn("(everything): Never use emoji.", listed[0])
        list(core.brain.converse_stream("drop the emoji rule"))
        self.assertEqual(core.rules.list(), [])


class ProjectRuleTests(TempHome):
    def test_project_rules_reach_the_design_the_plan_the_coder_and_the_review(self):
        rules = Rules(self.home.rules_file)
        rules.add("Write projects in TypeScript.", "projects")
        rules.add("Never use emoji.", "conversation")
        store, events = Store(self.home.db), EventFeed()
        client = FakeClient({"orchestrator": [DESIGN, PLAN, json.dumps({"verdict": "accept", "feedback": "ok"}),
                                              "Done."],
                             "coder": [call("done", summary="ok", complete=True)]})
        orchestrator = Orchestrator(client, store, Gate(store, events, lambda: "each_time"), events,
                                    rules=rules.texts)
        workspace = FakeWorkspace()
        workspace.commands = {"pytest": (0, "1 passed"), "git rev-parse": (0, "abc")}
        project = store.create_project("Greeter", "Greets people.")
        self.assertEqual(orchestrator.run(project.id, workspace, stop=threading.Event()), "done")
        systems = [(role, messages[0]["content"]) for role, messages, _ in client.calls]
        for role, system in systems[:4]:  # design, plan, coder, review
            self.assertIn("1. Write projects in TypeScript.", system, role)
            self.assertNotIn("emoji", system)
        summary = systems[-1][1]
        self.assertIn("Never use emoji.", summary)  # spoken to the owner, so their conversation rules apply
        self.assertNotIn("TypeScript", summary)


class RulesApiTests(TempHome):
    def setUp(self):
        super().setUp()
        self.core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                         noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.core.settings.port = 0
        self.token = self.home.new_token()
        self.server = api.build(self.core)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def post(self, path, body=None):
        return net.post_json(self.base + path, body or {}, timeout=5, headers={"X-Qwen-Token": self.token})

    def test_the_rules_tab_adds_lists_and_removes_rules_and_facts(self):
        added = self.post("/api/rules", {"text": "Call me Ben.", "applies_to": "everything"})
        self.assertEqual(added.status, 200)
        self.core.facts.add("My sister is Ana.")
        listed = net.request("GET", self.base + "/api/rules", timeout=5, headers={"X-Qwen-Token": self.token}).json()
        self.assertEqual([rule["text"] for rule in listed["rules"]], ["Call me Ben."])
        self.assertEqual(listed["rules"][0]["source"], "app")
        self.assertEqual(listed["facts"], ["My sister is Ana."])
        self.assertEqual(self.post("/api/rules", {"text": "Call me Ben."}).status, 400)
        self.assertEqual(self.post(f"/api/rules/{added.json()['id']}/delete").status, 200)
        self.assertEqual(self.post("/api/memory/forget", {"fact": "My sister is Ana."}).status, 200)
        self.assertEqual(self.post("/api/memory/forget", {"fact": "My sister is Ana."}).status, 404)
        self.assertEqual((self.core.rules.list(), self.core.facts.list()), ([], []))

    def test_speak_needs_the_apps_stream(self):
        self.assertFalse(self.post("/api/speak", {"text": "Hello."}).json()["queued"])
        self.core.streams = 1
        queued = self.post("/api/speak", {"text": "Hello."}).json()
        self.assertTrue(queued["queued"])
        self.assertEqual(self.core.events.recent(1)[0].say, "Hello.")
