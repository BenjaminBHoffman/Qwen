"""Personas, plugins, devices, presence, the brain, and the core's API and audio stream, with stand-ins."""

from __future__ import annotations

import json
import time
import unittest

import yaml
from fakes import FakeClient, FakeServer, TempHome, call

from qwenbot.devices import Devices, PairingError
from qwenbot.lifecycle import Lifecycle
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.personas import PersonaError, Personas
from qwenbot.plugins.mcp import Tool
from qwenbot.plugins.registry import PluginError, Plugins
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.voice import phrases
from qwenbot.settings import Settings
from qwenbot.util import net
from qwenbot.util.procs import Done
from qwenbot.voice import wsproto


class PersonaTests(TempHome):
    def setUp(self):
        super().setUp()
        self.personas = Personas(self.home)
        self.personas.seed()

    def test_seeded_default_and_round_trip(self):
        self.assertEqual([p.slug for p in self.personas.list()], ["qwen"])
        saved = self.personas.save({"name": "Ada", "personality": "Precise.", "reply_style": "Brief.",
                                    "voice": {"builtin": "bf_emma"}}, new=True)
        self.assertEqual(self.personas.get("ada").voice.builtin, saved.voice.builtin)
        with self.assertRaises(PersonaError):
            self.personas.save({"name": "Ada"}, new=True)

    def test_clips_need_a_rights_statement_and_stay_private(self):
        with self.assertRaisesRegex(PersonaError, "who is speaking"):
            self.personas.add_clip("qwen", b"RIFF....WAVE", "wav", transcript="hi", rights="")
        persona = self.personas.add_clip("qwen", b"RIFF....WAVE" * 100, "wav", transcript="Hello there.",
                                         rights="My own voice, recorded by me.")
        path = persona.clip_path(self.home)
        self.assertEqual(path.name, "qwen-voice.wav")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(persona.public(self.home)["voice"]["has_clip"])
        self.personas.save({"name": "Qwen", "personality": "Changed.", "voice": {"builtin": "af_heart"}})
        self.assertEqual(self.personas.get("qwen").voice.clip, "qwen-voice.wav")

    def test_the_persona_in_use_cant_be_deleted(self):
        self.personas.duplicate("qwen", "Copy")
        with self.assertRaises(PersonaError):
            self.personas.delete("qwen", active="qwen")
        self.personas.delete("copy", active="qwen")
        self.assertEqual([p.slug for p in self.personas.list()], ["qwen"])

    def test_old_personas_and_recordings_come_over_once(self):
        old = self.tmp / "assistant-home" / "config" / "personas"
        old.mkdir(parents=True)
        (old / "jarvis.yaml").write_text(yaml.safe_dump({
            "name": "Jarvis", "role_prompt": "You are Jarvis, calm and polite.", "reply_style": "Formal.",
            "voice": {"builtin": "bm_george", "recording": "jarvis-voice.wav",
                      "rights": "My friend Sam, who agreed."}}))
        (old / "jarvis-voice.wav").write_bytes(b"RIFF....WAVE" * 50)
        (old / "ultron.yaml").write_text(yaml.safe_dump({"name": "Ultron", "role_prompt": "Theatrical.",
                                                         "voice": {"builtin": "am_onyx"}}))
        self.assertEqual(self.personas.import_old(self.tmp / "assistant-home"), ["jarvis", "ultron"])
        jarvis = self.personas.get("jarvis")
        self.assertEqual((jarvis.personality, jarvis.voice.clip), ("You are Jarvis, calm and polite.",
                                                                   "jarvis-voice.wav"))
        self.assertEqual(self.personas.import_old(self.tmp / "assistant-home"), [])


class PluginTests(TempHome):
    class Server:
        def __init__(self, name, command, **kwargs):
            self.name = name
            self.calls = []

        def tools(self):
            return [Tool("read_note", "Read a note", {"type": "object", "properties": {}}, True),
                    Tool("delete_note", "Delete a note", {}, False)]

        def call(self, tool, arguments):
            self.calls.append(tool)
            return f"{tool} ok"

        def close(self):
            pass

    def test_only_read_only_or_trusted_tools_reach_the_brain(self):
        plugins = Plugins(self.home.mcp_file, self.home.logs, server_factory=self.Server)
        plugins.add("notes", "notes-server --stdio")
        names = [t["function"]["name"] for t in plugins.tools_for_brain()]
        self.assertEqual(names, ["mcp__notes__read_note"])
        self.assertEqual(plugins.call("mcp__notes__read_note", {}), "read_note ok")
        plugins.set_trusted("notes", "delete_note", True)
        self.assertIn("mcp__notes__delete_note", [t["function"]["name"] for t in plugins.tools_for_brain()])
        reloaded = Plugins(self.home.mcp_file, self.home.logs, server_factory=self.Server)
        self.assertEqual(reloaded.entries[0].trusted, ["delete_note"])
        with self.assertRaises(PluginError):
            plugins.add("Bad Name!", "x")


class DeviceTests(TempHome):
    def test_pairing_codes_work_once_and_keys_are_checked(self):
        devices = Devices(self.home.devices, self.home.pairing)
        code = devices.start_pairing()
        with self.assertRaises(PairingError):
            devices.redeem("AAAA-AAAA", "iPhone")
        key = devices.redeem(code.lower(), "iPhone")
        self.assertEqual(devices.check(key).name, "iPhone")
        with self.assertRaises(PairingError):
            devices.redeem(code, "iPad")
        self.assertTrue(devices.remove("iphone"))
        self.assertIsNone(devices.check(key))


class LifecycleTests(unittest.TestCase):
    def test_awake_then_dozing_then_asleep(self):
        now = [0.0]
        settings = Settings()
        seen = []
        life = Lifecycle(lambda: settings, clock=lambda: now[0])
        life.on_change(seen.append)
        life.wake()
        now[0] = 121
        life.tick()
        now[0] = 121 + 30 * 60
        life.tick()
        self.assertEqual(seen, ["awake", "dozing", "asleep"])


class BrainTests(TempHome):
    def make_core(self, script):
        core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "no noca here")), transcriber=None,
                    speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def test_a_cold_brain_says_so_first(self):
        core = Core(self.home, client=FakeClient({"brain": ["Hi."]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        said = [e["text"] for e in core.brain.converse_stream("hello") if e["type"] == "say"]
        self.assertEqual(said[1:], ["Hi."])
        self.assertIn(said[0].replace(f", {core.owner()}", "") if core.owner() else said[0],
                      [line.format(n="", c="") for line in phrases.WAKING])  # a quick line of its own first

    def test_a_vague_brief_is_refused_and_a_good_one_queued(self):
        core = self.make_core({"brain": [
            call("start_project", title="App", brief="an app"),
            "Tell me more about what it should do.",
            call("start_project", title="Recipe scaler", brief="A command-line tool that scales recipe ingredient "
                                                               "amounts to a new number of servings."),
            "I've started it."]})
        first = [e for e in core.brain.converse_stream("make an app") if e["type"] == "say"]
        self.assertEqual(first[0]["text"], "Tell me more about what it should do.")
        tool_result = core.brain._history[-1][2]["content"]
        self.assertIn("too thin", tool_result)
        list(core.brain.converse_stream("a recipe scaler for the command line"))
        self.assertEqual(core.store.projects()[0].title, "Recipe scaler")
        self.assertTrue(core.client.calls[-1][1][0]["content"].count("Recipe scaler") >= 1)

    def test_approvals_only_through_the_tool_and_context_lists_them(self):
        core = self.make_core({"brain": [lambda m, t: call("approve", id=core.gate.pending()[0].id), "Done."]})
        project = core.store.create_project("P", "p")
        approval = core.store.request_approval(project.id, "deliver", "copy P to your Mac", "copy")
        list(core.brain.converse_stream("yes, go ahead and copy it"))
        self.assertEqual(core.store.approval(approval.id).status, "approved")
        self.assertIn(f"id {approval.id}: copy P to your Mac", core.client.calls[0][1][0]["content"])

    def test_a_model_failure_is_said_not_raised(self):
        class Broken(FakeClient):
            def stream(self, *a, **k):
                from qwenbot.models.client import ModelError
                raise ModelError("The brain core didn't start. Its log is in data/logs.")
                yield  # pragma: no cover

        core = self.make_core({})
        core.brain.client = Broken()
        said = [e["text"] for e in core.brain.converse_stream("hello") if e["type"] == "say"]
        self.assertTrue(said[-1].startswith("Sorry, I can't think right now."))


class ApiTests(TempHome):
    def setUp(self):
        super().setUp()
        self.core = Core(self.home, client=FakeClient({"brain": ["Hello there. How can I help?"] * 5}),
                         servers={r: FakeServer(r) for r in catalog.ROLES},
                         noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "no noca")), transcriber=None,
                         speaker=None)
        self.core.settings.port = 0
        self.core.scheduler.release(self.core.scheduler.acquire("brain"))
        self.token = self.home.new_token()
        self.server = api.build(self.core)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def get(self, path, **headers):
        return net.request("GET", self.base + path, timeout=5, headers={"X-Qwen-Token": self.token, **headers})

    def post(self, path, body=None, **headers):
        return net.post_json(self.base + path, body or {}, timeout=5, headers={"X-Qwen-Token": self.token,
                                                                                **headers})

    def test_the_app_needs_the_token_and_no_origin(self):
        self.assertEqual(net.request("GET", self.base + "/api/summary", timeout=5).status, 401)
        self.assertEqual(self.get("/api/summary", Origin="http://evil.example").status, 403)
        self.assertEqual(net.request("GET", self.base + "/api/health", timeout=5).status, 200)
        summary = self.get("/api/summary").json()
        self.assertEqual((summary["name"], summary["persona"]["slug"]), ("Qwen", "qwen"))

    def test_projects_approvals_and_personas_through_the_api(self):
        created = self.post("/api/projects", {"title": "Budget CLI", "brief": "Track spending from CSV files "
                                                                            "and print monthly totals."}).json()
        self.assertEqual(created["status"], "queued")
        approval = self.core.store.request_approval(created["id"], "deliver", "copy", "d")
        self.assertEqual(self.post(f"/api/approvals/{approval.id}", {"approved": True}).status, 200)
        self.assertEqual(self.post(f"/api/approvals/{approval.id}", {"approved": False}).status, 409)
        saved = self.post("/api/personas", {"name": "Ada", "personality": "Precise.", "new": True})
        self.assertEqual(saved.status, 200)
        self.assertEqual(self.post("/api/personas/ada/use").json()["active"], "ada")
        clip = net.request("POST", self.base + "/api/personas/ada/clip?type=wav&rights=x", body=b"RIFF" * 10,
                           timeout=5, headers={"X-Qwen-Token": self.token})
        self.assertEqual(clip.status, 400)
        self.assertIn("who is speaking", clip.json()["error"])
        refused = self.post("/api/settings", {"changes": {"noca.workbench_vm": "x"}})
        self.assertEqual(refused.status, 400)
        self.assertEqual(self.post("/api/settings", {"changes": {"corner": "top-left"}}).status, 200)
        self.assertEqual(self.core.settings.corner, "top-left")

    def test_remote_routes_are_off_until_enabled_and_need_the_tailnet(self):
        page = net.request("GET", self.base + "/remote", timeout=5)
        self.assertEqual(page.status, 404)
        self.core.settings.remote.enabled = True
        self.assertEqual(net.request("GET", self.base + "/remote", timeout=5).status, 403)
        via_tailnet = net.request("GET", self.base + "/remote", timeout=5, headers={"Host": "mac.tail1.ts.net"})
        self.assertEqual(via_tailnet.status, 200)
        status = net.request("GET", self.base + "/remote/api/status", timeout=5, headers={"Host": "mac.tail1.ts.net"})
        self.assertEqual(status.status, 401)

    def test_the_audio_stream_answers_a_typed_turn(self):
        self.core.lifecycle.wake()
        socket = wsproto.connect(f"ws://127.0.0.1:{self.server.port}/api/stream", timeout=5,
                                 headers={"X-Qwen-Token": self.token})
        try:
            socket.send_json({"type": "hello", "rate": 16000, "format": "s16le", "channels": 1})
            messages = []
            deadline = time.monotonic() + 5
            sent = False
            while time.monotonic() < deadline:
                received = socket.receive()
                if received is None:
                    break
                kind, payload = received
                if kind != wsproto.TEXT:
                    continue
                message = json.loads(payload)
                messages.append(message)
                if message["type"] == "ready" and not sent:
                    socket.send_json({"type": "text", "text": "hello"})
                    sent = True
                if message["type"] == "done":
                    break
        finally:
            socket.close()
        said = [m["text"] for m in messages if m["type"] == "say"]
        self.assertEqual(said, ["Hello there.", "How can I help?"])
        self.assertFalse([m for m in messages if m["type"] == "say" and m["audio"]])


if __name__ == "__main__":
    unittest.main()


class QwenNameTests(TempHome):
    def test_the_defaults_say_qwen_and_avoid_the_old_ports(self):
        from qwenbot import settings as settings_module
        from qwenbot.models import catalog as catalog_module

        defaults = settings_module.load(self.home)
        self.assertEqual((defaults.name, defaults.wake_phrase, defaults.persona), ("Qwen", "Qwen wake up", "qwen"))
        self.assertEqual(defaults.voice.wake_sounds_like, "kwen wake up")
        used = {defaults.port, defaults.models.gateway_port, *catalog_module.PORTS.values()}
        self.assertFalse(used & {8765, 8080, 8081, 8082, 8888})
        settings_module.save(self.home, defaults)
        self.assertEqual(settings_module.load(self.home), defaults)

    def test_the_wake_phrase_trains_on_the_old_projects_near_misses(self):
        from qwenbot.voice import wakedata
        from qwenbot.voice.wakeword import model_name

        self.assertEqual(model_name("Qwen wake up"), "qwen_wake_up")
        planned = wakedata.plan("kwen wake up")
        positives = {text for kind, text, _ in planned if kind == "positive"}
        negatives = {text for kind, text, _ in planned if kind == "negative"}
        self.assertIn("kwen, wake up", positives)
        self.assertTrue({"queen wake up", "Gwen wake up", "when we wake up"} <= negatives)
        self.assertIn("hey Ruben", wakedata.negatives_for("hey Nova"))

    def test_import_old_brings_personas_and_the_trained_wake_model_without_overwriting(self):
        from qwenbot import cli

        old = self.tmp / "assistant-home"
        (old / "config" / "personas").mkdir(parents=True)
        (old / "config" / "personas" / "qwen.yaml").write_text(yaml.safe_dump({
            "name": "Qwen", "role_prompt": "Calm and warm.", "voice": {"builtin": "af_heart"}}))
        (old / "data" / "wakewords").mkdir(parents=True)
        (old / "data" / "wakewords" / "qwen_wake_up.onnx").write_bytes(b"model")
        takes = old / "data" / "wakeword" / "recorded" / "positive"
        takes.mkdir(parents=True)
        (takes / "take-01.wav").write_bytes(b"RIFF")
        said = []
        self.assertEqual(cli.main(["import-old", str(old)], out=said.append), 0)
        self.assertEqual(Personas(self.home).get("qwen").personality, "Calm and warm.")
        self.assertEqual((self.home.wakewords / "qwen_wake_up.onnx").read_bytes(), b"model")
        self.assertTrue((self.home.data / "wakeword" / "recorded" / "positive" / "take-01.wav").exists())
        (self.home.wakewords / "qwen_wake_up.onnx").write_bytes(b"newer")
        cli.main(["import-old", str(old)], out=said.append)
        self.assertEqual((self.home.wakewords / "qwen_wake_up.onnx").read_bytes(), b"newer")
        self.assertIn("No new personas to bring over.", said)
