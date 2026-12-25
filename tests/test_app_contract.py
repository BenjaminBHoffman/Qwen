"""The app and the core agree: every answer the Mac app decodes, taken from a running core (with stand-in models)
and filled with a project, milestones, an approval, a notice, a plugin, and a paired device, decodes as QwenKit's
Models.swift says, field by field. A mismatch would leave the app on "Qwen's core is starting..." with no reason."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path

from fakes import ROOT, FakeClient, FakeServer, TempHome

from qwenbot import appcontract
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.util import net
from qwenbot.util.procs import Done

MODELS = ROOT / "macos" / "Qwen" / "Sources" / "QwenKit" / "Models.swift"


class CheckerTests(unittest.TestCase):
    structs = appcontract.models("""
public struct Thing: Decodable, Equatable {
    public var name: String
    public var count: Int
    public var size: Double
    public var note: String?
    public var tags: [String]
    public var parts: [String: Part]
    public var id: String { name }
}

public struct Part: Decodable, Equatable {
    public var deliveredTo: String
}
""")

    def test_a_matching_answer_has_no_problems_and_extra_keys_are_fine(self):
        good = {"name": "a", "count": 2, "size": 3, "note": None, "tags": ["x"], "parts": {"p": {"delivered_to": ""}},
                "extra": 1}
        self.assertEqual(appcontract.problems(good, "Thing", self.structs), [])

    def test_each_kind_of_mismatch_is_named_by_its_path(self):
        bad = {"name": "a", "count": True, "size": "big", "tags": "x", "parts": {"p": {}}}
        self.assertEqual(appcontract.problems(bad, "Thing", self.structs, "thing"), [
            "thing.count: should be Int, not bool (True)",
            "thing.size: should be Double, not str ('big')",
            "thing.tags: should be a list, not str",
            "thing.parts.p.delivered_to: missing, and the app needs it",
        ])

    def test_a_comment_after_a_property_is_not_part_of_its_type(self):
        # RulesInfo.style has one; it used to hide the `?`, so an optional field was checked as a required one.
        structs = appcontract.models("""
public struct Info: Decodable, Equatable {
    public var style: [String]?  // how Qwen talks to the owner (grow.py)
    public var name: String // its name
}
""")
        self.assertEqual(structs["Info"], [("style", ("optional", ("list", ("named", "String")))),
                                           ("name", ("named", "String"))])
        self.assertEqual(appcontract.problems({"name": "x"}, "Info", structs), [])

    def test_the_real_models_are_read(self):
        structs = appcontract.load(MODELS)
        self.assertIn(("inUse", ("named", "Int")), structs["RoleStatus"])
        self.assertNotIn("id", dict(structs["PersonaInfo"]))  # computed, not decoded


class LiveContractTests(TempHome):
    def setUp(self):
        super().setUp()
        self.core = Core(self.home, client=FakeClient({"brain": ["Hello."] * 3}),
                         servers={role: FakeServer(role) for role in catalog.ROLES},
                         noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "no noca here")), transcriber=None,
                         speaker=None)
        self.core.settings.port = 0
        self.core.settings.remote.enabled = True
        self.core.scheduler.release(self.core.scheduler.acquire("brain"))
        self.token = self.home.new_token()
        self.server = api.build(self.core)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.structs = appcontract.load(MODELS)
        self.fill()

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def fill(self):
        core = self.core
        project = core.store.create_project("Recipe scaler", "Scale recipes by servings, with tests.")
        core.store.set_plan(project.id, [{"title": "Scaffold", "goal": "pytest", "acceptance": {"command": "true"}},
                                         {"title": "Scale", "goal": "scale", "acceptance": {"command": "true"}}])
        core.store.update_milestone(project.id, 0, status="done", commit_id="c1")
        core.store.update(project.id, status="building", phase="Milestone 2: Scale")
        waiting = core.store.create_project("Budget CLI", "Track spending from CSV files.")
        core.store.update(waiting.id, status="waiting", question="Which currency?")
        core.store.request_approval(project.id, "deliver", "copy Recipe scaler to your Mac", "Copy it")
        core.events.notify_after = 0
        core.events.add("approval", "I need your okay.", target="x")
        core.events.add("progress", "Milestone 1 is done.")
        core.runner._current = (project.id, threading.Event())
        core.plugins.add("notes", "notes-server --stdio")
        core.devices.add("Shortcut")
        core.rules.add("Never use emoji.", "conversation")
        core.facts.add("My sister is Ana.")
        core.set_traits("qwen", {"formality": 0.5, "pace": -0.25})  # the Customize panel, with Grow's changes
        core.adjust_talk("faster", 1, False)
        core.adjust_talk("playful", 2, False)
        message = core.chat.add("you", "Qwen, what's the weather?")  # the Chat tab's transcript
        core.chat.extend(core.chat.add("qwen", "Sunny."), "About seventy.")
        core.chat.add("qwen", "Milestone 1 of 3 is done.", "update")
        assert message
        core.trail.add("command", "pytest -q", "3 passed", True, "Recipe scaler")  # the workspace window's trail
        core.trail.add("file", "src/scale.py", "12 lines", None, "Recipe scaler")

    def get(self, path):
        response = net.request("GET", self.base + path, timeout=5, headers={"X-Qwen-Token": self.token})
        self.assertEqual(response.status, 200, f"{path}: {response.body[:200]!r}")
        return response.json()

    def test_every_answer_the_app_reads_decodes(self):
        for path, kind in appcontract.APP_READS:
            with self.subTest(path=path):
                answer = self.get(path)
                self.assertEqual(appcontract.problems(answer, kind, self.structs, path), [])

    def test_the_lists_were_really_filled(self):
        qwen = self.get("/api/personas")["personas"][0]
        self.assertEqual((len(qwen["changes"]), qwen["traits"]["formality"], qwen["effective"]["humor"]),
                         (2, 0.5, 0.5))
        self.assertEqual(set(qwen["notes"]), {"pace", "humor"})
        trail = self.get("/api/workspace")["entries"]
        self.assertEqual([entry["ok"] for entry in trail[-2:]], [True, None])  # a file has no "ok": optional in the app
        chat = self.get("/api/chat")["messages"]
        self.assertIn("update", [m["kind"] for m in chat[:-3]])  # the projects' announcements, as they were made
        self.assertEqual([m["kind"] for m in chat[-3:]], ["spoken", "spoken", "update"])
        summary = self.get("/api/summary")
        self.assertEqual(summary["current"]["title"], "Recipe scaler")
        self.assertEqual(len(summary["approvals"]), 1)
        self.assertTrue(summary["notices"])
        self.assertIn("notes", [plugin["name"] for plugin in self.get("/api/plugins")])
        self.assertEqual(self.get("/api/devices")["paired"][0]["name"], "Shortcut")

    def test_answers_to_the_apps_actions_decode_too(self):
        pairing = net.post_json(self.base + "/api/devices/pair", {}, timeout=5, headers={"X-Qwen-Token": self.token})
        self.assertEqual(appcontract.problems(pairing.json(), "PairingCode", self.structs), [])
        deleted = net.post_json(self.base + "/api/voiceid/delete", {}, timeout=5,
                                headers={"X-Qwen-Token": self.token})
        self.assertEqual(appcontract.problems(deleted.json(), "VoiceIDStatus", self.structs), [])

    def test_the_swift_tests_sample_summary_matches_what_the_core_sends(self):
        # QwenKitTests decodes a hand-written summary; the core's real one must have at least those fields.
        source = (Path(ROOT) / "macos" / "Qwen" / "Tests" / "QwenKitTests" / "QwenKitTests.swift").read_text()
        self.assertIn('"delivered_to"', source)
        self.assertIn("delivered_to", self.get("/api/summary")["projects"][0])


if __name__ == "__main__":
    unittest.main()
