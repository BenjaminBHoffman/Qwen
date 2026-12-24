"""The Mac app's API (Q-APP2, Q-APP3, Q-APP6, Q-LOC1, Q-LOC2, Q-NOTE3, Q-TASK3, Q-TASK4, Q-PLUG1): phase Q7. Through
the voice server's HTTP, on real services, with stand-ins only for the model, recognition, speech, and osascript."""

from __future__ import annotations

import base64
import http.client
import imaplib
import json
import socket
import stat
import threading
import time
import types
import unittest
from typing import Any

import yaml

from assistant.core.artifacts import Artifacts
from assistant.core.lifecycle import Lifecycle
from assistant.core.notify import AppNotices, Notifier
from assistant.core.plugin import PluginContext, _import
from assistant.core.remote import Devices
from assistant.core.services import BUILTIN_PLUGINS, start
from assistant.core.settings import load_settings
from assistant.core.taskstore import Step
from assistant.plugins.mail.plugin import MailPlugin
from assistant.voice.app import build
from assistant.voice.appapi import EDITABLE, TITLES, AppApi
from assistant.voice.assistant import Assistant
from assistant.voice.engines import wav_bytes
from assistant.voice.persona import init_personas, load_persona
from assistant.voice.server import VoiceServer, VoiceSettings
from tests.helpers import TempDirTestCase, make_home
from tests.test_conversation import Phone, Streamer
from tests.test_lifecycle import Clock
from tests.test_stream import Hears
from tests.voice_fakes import FakeSpeaker

TAILNET = "mac.tail1234.ts.net"
SETTINGS = """\
# The owner's own notes stay where they are.
name: Qwen
plugins: [phone]                   # capabilities
brain:
  model: local/qwen4               # the brain
voice:
  persona: qwen                    # who Qwen sounds like
  wake_threshold: 0.5
notify:
  desktop: true
telemetry:
  enabled: false
announce:
  quiet_hours: ""
gate:
  ask: []                          # always ask
"""


class AppApiTestCase(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.banners: list[list[str]] = []
        self.home = make_home(self.tmp, SETTINGS)
        init_personas(self.home)
        notifier = Notifier(desktop=True, run=self._osascript)
        self.services = start(self.home, backends={"local": Streamer()}, builtin={"phone": Phone}, notifier=notifier)
        self.kicks: list[int] = []
        self.services.executor = types.SimpleNamespace(kick=lambda: self.kicks.append(1))
        self.assistant = Assistant(self.services)
        self.server = VoiceServer(self.assistant, settings=VoiceSettings(port=0, tailnet_host=TAILNET),
                                  devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"),
                                  artifacts=Artifacts(self.tmp / "artifacts"), state_path=self.tmp / "voice.json",
                                  transcriber=Hears(), speaker=FakeSpeaker())
        self.notices = AppNotices()
        notifier.app = self.notices
        self.server.app_api = AppApi(self.services, self.server, self.notices)
        self.server.start()
        self.addCleanup(self.server.stop)

    def _osascript(self, command: list[str], **_options: Any) -> Any:
        self.banners.append(command)
        return types.SimpleNamespace(returncode=0)

    def call(self, method: str, path: str, body: Any = None, *, headers: dict[str, str] | None = None,
             host: str | None = None) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=20)
        sent = {"Host": host or f"127.0.0.1:{self.server.port}", "X-Assistant-Token": self.server.token,
                **(headers or {})}
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None:
            sent["Content-Type"] = "application/json"
        connection.request(method, path, body=payload, headers=sent)
        response = connection.getresponse()
        data = json.loads(response.read() or b"null")
        connection.close()
        return response.status, data

    def get(self, path: str) -> Any:
        status, data = self.call("GET", f"/api/app/{path}")
        self.assertEqual(status, 200, data)
        return data

    def post(self, path: str, body: dict[str, Any], status: int = 200) -> Any:
        answered, data = self.call("POST", f"/api/app/{path}", body)
        self.assertEqual(answered, status, data)
        return data

    def yaml_text(self) -> str:
        return self.home.assistant_yaml.read_text(encoding="utf-8")


class SummaryTests(AppApiTestCase):
    def test_the_summary_has_the_menu_bars_state_counts_and_the_wake_listeners_needs(self) -> None:
        summary = self.get("summary")
        self.assertEqual({key: summary[key] for key in ("name", "state", "lifecycle", "working", "current",
                                                         "approvals", "speaking", "speech", "voice", "persona")},
                         {"name": "Qwen", "state": "on", "lifecycle": None, "working": 0, "current": "",
                          "approvals": 0, "speaking": False, "speech": True, "voice": True, "persona": "qwen"})
        self.assertEqual(summary["wake"], {"word": "", "threshold": 0.5, "ready": False}, "the wake word is off")
        self.assertEqual((summary["notifications"], summary["last"]), ([], 0))
        store = self.services.taskstore
        working = store.add("research standing desks", steps=[Step("phone.read")])
        store.claim(working.id)
        waiting = store.add("text Sam", steps=[Step("phone.send")])
        store.claim(waiting.id)
        store.hold_step(waiting.id, 0, "Send it to Sam?")
        self.server.lifecycle = Lifecycle(clock=Clock())
        summary = self.get("summary")
        self.assertEqual((summary["state"], summary["lifecycle"]["state"]), ("dozing", "dozing"))
        self.assertEqual((summary["working"], summary["current"], summary["approvals"]),
                         (1, "research standing desks", 1))

    def test_notifications_go_to_the_app_while_it_polls_and_to_a_banner_otherwise(self) -> None:
        notifier = self.services.notifier
        notifier.send("Qwen: finished", "The brief is ready.")
        self.assertEqual(len(self.banners), 1, "no app yet, so a banner")
        self.get("summary?notify=1")
        notifier.send("Qwen: needs your approval", "Text Sam?", kind="approval", target="3", urgent=True)
        self.assertEqual(len(self.banners), 1, "the app shows it: never both")
        summary = self.get("summary?after=0&notify=1")
        self.assertEqual(summary["notifications"], [{"id": 1, "title": "Qwen: needs your approval",
                                                     "message": "Text Sam?", "urgent": True, "kind": "approval",
                                                     "target": "3"}])
        self.assertEqual(self.get("summary?after=1&notify=1")["notifications"], [], "each once")
        self.get("summary?notify=0")
        notifier.send("Qwen: finished", "Done.")
        self.assertEqual(len(self.banners), 2, "an app that may not post them gets a banner instead")

    def test_the_app_counts_as_connected_only_while_it_keeps_asking(self) -> None:
        clock = Clock()
        notices = AppNotices(fresh=5, clock=clock)
        self.assertFalse(notices.connected())
        notices.seen(True)
        clock.advance(4.9)
        self.assertTrue(notices.connected())
        clock.advance(0.2)
        self.assertFalse(notices.connected(), "an app that stopped asking (quit, or crashed)")
        for number in range(60):
            notices.add("Qwen", f"update {number}")
        self.assertEqual((len(notices.after(0)), notices.after(0)[0]["id"], notices.last_id), (50, 11, 60))


class TaskTests(AppApiTestCase):
    def test_tasks_are_listed_with_their_steps_and_changed_as_by_voice(self) -> None:
        store = self.services.taskstore
        first = store.add("research standing desks", steps=[Step("phone.read", why="see what Sam said")])
        listed = self.get("tasks")
        self.assertEqual(listed["tasks"][0]["steps"], [{"action": "phone.read", "why": "see what Sam said",
                                                        "status": "pending", "say": ""}])
        self.assertEqual((listed["tasks"][0]["status"], listed["tasks"][0]["progress"]), ("queued", "0 of 1 step"))
        self.assertEqual(self.post("tasks", {"id": first.id, "action": "priority", "priority": 99})["task"]["priority"],
                         10, "no higher than urgent")
        later = store.add("email me the summary", deferred=True)
        self.assertFalse(self.post("tasks", {"id": later.id, "action": "start"})["task"]["deferred"])
        self.assertEqual(self.post("tasks", {"id": first.id, "action": "cancel"})["say"],
                         f"Task {first.id} is cancelled.")
        self.assertEqual(len(self.kicks), 3, "the executor hears of each change")
        refused = self.post("tasks", {"id": first.id, "action": "resume"}, status=409)
        self.assertIn("can't be queued", refused["error"])
        self.post("tasks", {"id": 99, "action": "pause"}, status=409)
        self.post("tasks", {"id": first.id, "action": "explode"}, status=400)

    def test_a_waiting_task_is_approved_through_the_conversations_own_decision(self) -> None:
        store = self.services.taskstore
        task = store.add("text Sam", steps=[Step("phone.send")])
        store.claim(task.id)
        store.hold_step(task.id, 0, "Send it to Sam?")
        self.assertEqual(self.get("tasks")["approvals"],
                         [{"target": f"task {task.id}", "summary": "text Sam", "why": "Send it to Sam?"}])
        answer = self.post("tasks", {"id": task.id, "action": "approve"})
        self.assertEqual((answer["say"], answer["task"]["status"]), ("Okay, I'll carry on.", "queued"))

    def test_schedules_are_listed_and_cancelled_or_resumed(self) -> None:
        from assistant.core.schedules import Rule

        made = self.services.schedules.add("the morning brief", Rule("daily", ((8, 30),)), "every day at 8:30 AM")
        [listed] = self.get("tasks")["schedules"]
        self.assertEqual((listed["id"], listed["said"], listed["on"]), (made.id, "every day at 8:30 AM", True))
        self.assertFalse(self.post("schedules", {"id": made.id, "action": "cancel"})["on"])
        self.assertTrue(self.post("schedules", {"id": made.id, "action": "resume"})["on"])
        self.post("schedules", {"id": 99, "action": "cancel"}, status=404)


class PersonaAndCapabilityTests(AppApiTestCase):
    def test_personas_are_listed_and_switching_keeps_the_owners_comments(self) -> None:
        listed = self.get("personas")
        self.assertEqual((listed["active"], listed["running"]), ("qwen", "qwen"))
        names = {item["slug"]: item for item in listed["personas"]}
        self.assertEqual(set(names), {"qwen", "jarvis", "ultron"})
        self.assertEqual((names["jarvis"]["name"], names["jarvis"]["problem"]), ("Jarvis", ""))
        self.assertTrue(names["jarvis"]["voice"])
        answer = self.post("personas", {"slug": "jarvis"})
        self.assertFalse(answer["restart"], "Q-PERS1: switching applies at once, with no restart")
        self.assertIn("  persona: jarvis                    # who Qwen sounds like", self.yaml_text())
        self.assertEqual((self.get("personas")["active"], self.get("personas")["running"]), ("jarvis", "jarvis"))
        role = load_persona(self.home, "jarvis").settings.role_prompt
        self.assertIn(role, self.assistant.talk_rules, "the brain speaks as Jarvis from the next turn")
        self.assertIs(self.server.conversation, self.assistant, "the same conversation goes on")
        before = self.yaml_text()
        self.assertIn("There's no persona called 'nobody'", self.post("personas", {"slug": "nobody"}, 400)["error"])
        self.assertEqual(self.yaml_text(), before)

    def test_capabilities_are_listed_and_turned_on_or_off_in_plugins(self) -> None:
        listed = {item["name"]: item for item in self.get("capabilities")["capabilities"]}
        self.assertEqual(set(listed), {*BUILTIN_PLUGINS, "phone"})
        self.assertEqual({key: listed["phone"][key] for key in ("title", "on", "running", "builtin")},
                         {"title": "Phone", "on": True, "running": True, "builtin": False})
        self.assertEqual((listed["weather"]["title"], listed["weather"]["on"]), ("Weather", False))
        answer = self.post("capabilities", {"name": "weather", "on": True})
        self.assertTrue(answer["restart"])
        self.assertIn("plugins: [phone, weather]                   # capabilities", self.yaml_text(),
                      "the comment where it was")
        self.post("capabilities", {"name": "weather", "on": False})
        self.assertEqual(load_settings(self.home).plugins, ["phone"])
        self.post("capabilities", {"name": "telepathy", "on": True}, status=404)
        checked = self.get("capabilities?check=1")
        self.assertTrue(checked["checked"])
        self.assertEqual({item["name"]: item["checks"] for item in checked["capabilities"]}["phone"], [],
                         "the phone stand-in has no checks of its own")

    def test_the_built_in_titles_are_the_capabilities_own(self) -> None:
        for name, target in BUILTIN_PLUGINS.items():
            with self.subTest(name=name):
                cls = _import(target) if isinstance(target, str) else target
                self.assertEqual(TITLES[name], cls.title)


class PersonaEditingTests(AppApiTestCase):
    """Creating, editing, duplicating, recording, and previewing personas from the app (Q-PERS1, Q-PERS2, Q-CONV4)."""

    def upload(self, query: str, data: bytes, kind: str = "audio/wav") -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=20)
        connection.request("POST", f"/api/app/personas/recording?{query}", body=data,
                           headers={"Host": f"127.0.0.1:{self.server.port}", "X-Assistant-Token": self.server.token,
                                    "Content-Type": kind})
        response = connection.getresponse()
        answer = json.loads(response.read() or b"null")
        connection.close()
        return response.status, answer

    def personas(self) -> dict[str, Any]:
        return {item["slug"]: item for item in self.get("personas")["personas"]}

    def test_a_persona_is_made_edited_and_used_at_once(self) -> None:
        listed = self.get("personas")
        self.assertIn("bm_george", listed["voices"])
        made = {"slug": "friday", "name": "Friday", "role": "You are Friday, brisk and warm.", "style": "Short.",
                "builtin": "bf_emma", "new": True}
        self.post("personas/save", made)
        self.assertEqual((self.personas()["friday"]["builtin"], self.personas()["friday"]["voice"]),
                         ("bf_emma", "bf_emma"))
        self.assertIn("already a persona", self.post("personas/save", made, status=400)["error"])
        for wrong, said in (({"builtin": "robot"}, "isn't one of Kokoro's voices"), ({"role": " "}, "personality"),
                            ({"slug": "Friday!"}, "lower case"), ({"name": "x" * 41}, "at most 40")):
            with self.subTest(wrong=wrong):
                self.assertIn(said, self.post("personas/save", {**made, "new": False, **wrong}, status=400)["error"])
        self.post("personas", {"slug": "friday"})
        self.assertIn("You are Friday, brisk and warm.", self.assistant.talk_rules)
        self.post("personas/save", {**made, "role": "You are Friday, calm.", "builtin": "", "new": False})
        self.assertIn("You are Friday, calm.", self.assistant.talk_rules, "editing the persona in use applies at once")
        self.assertEqual(self.personas()["friday"]["voice"], "af_heart", "no voice of its own: the default")
        self.post("personas/duplicate", {"from": "friday", "slug": "friday-2", "name": "Friday Two"})
        self.assertEqual(self.personas()["friday-2"]["role"], "You are Friday, calm.")

    def test_a_recording_needs_a_rights_statement_and_is_kept_privately(self) -> None:
        clip = wav_bytes([0.0] * 2400)
        status, answer = self.upload("slug=jarvis", clip)
        self.assertEqual(status, 400)
        self.assertIn("Say who is speaking", answer["error"])
        self.assertEqual(self.upload("slug=jarvis&rights=Mine", b"not audio at all")[0], 400, "not a WAV")
        self.assertEqual(self.upload("slug=jarvis&rights=Mine", clip, "audio/ogg")[0], 400, "not a known type")
        status, answer = self.upload("slug=jarvis&rights=My+own+voice&transcript=Hello+there%2C+it%27s+me.", clip)
        self.assertEqual(status, 200, answer)
        kept = self.home.config / "personas" / "jarvis-voice.wav"
        self.assertEqual((kept.read_bytes(), stat.S_IMODE(kept.stat().st_mode)), (clip, 0o600))
        jarvis = self.personas()["jarvis"]
        self.assertEqual((jarvis["recording"], jarvis["rights"], jarvis["transcript"], jarvis["cloned"]),
                         (True, "My own voice", "Hello there, it's me.", False), "no cloning engine in this test")
        self.post("personas/duplicate", {"from": "jarvis", "slug": "jarvis-2", "name": "Jarvis Two"})
        self.assertTrue((self.home.config / "personas" / "jarvis-2-voice.wav").exists(), "its own copy")
        self.post("personas/forget", {"slug": "jarvis"})
        self.assertFalse(kept.exists())
        self.assertEqual((self.personas()["jarvis"]["recording"], self.personas()["jarvis"]["rights"]), (False, ""))

    def test_a_preview_is_a_sample_of_that_voice(self) -> None:
        answer = self.post("personas/preview", {"slug": "jarvis"})
        self.assertEqual(base64.b64decode(answer["wav"])[:4], b"RIFF")
        self.assertEqual(self.server.speaker.calls[-1][0], "Hello, I'm Jarvis. This is how I sound.")
        self.post("personas/preview", {"slug": "jarvis", "builtin": "robot"}, status=400)
        self.server.speaker = None
        self.post("personas/preview", {"slug": "jarvis"}, status=409)


class FakeImap:
    accepted = ("you@example.com", "abcdefghijklmnop")

    def __init__(self, host: str, timeout: float = 30) -> None:
        self.host = host

    def login(self, user: str, password: str) -> None:
        if (user, password) != self.accepted:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def logout(self) -> None:
        pass


class FakeKeychain:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, user: str) -> str | None:
        return self.items.get((service, user))

    def set_password(self, service: str, user: str, password: str) -> None:
        self.items[(service, user)] = password


KEYCHAIN = FakeKeychain()


class SetupMail(MailPlugin):
    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx, keychain=KEYCHAIN, imap=FakeImap)


class SetupSheetTests(AppApiTestCase):
    """Setup sheets (Q-PLUG2): Gmail first, with its app password tried, then kept only in the Keychain."""

    def setUp(self) -> None:
        KEYCHAIN.items.clear()
        super().setUp()

    def test_gmails_sheet_tries_the_password_and_keeps_it_only_in_the_keychain(self) -> None:
        self.services.plugins.append(SetupMail(PluginContext(self.home.root, self.services.log)))
        sheet = self.get("setup?name=mail")
        self.assertEqual([field["key"] for field in sheet["fields"]], ["user", "name", "password", "permission",
                                                                       "calendar"])
        self.assertEqual({field["key"]: field["value"] for field in sheet["fields"]}["password"], "", "none yet")
        self.assertEqual(sheet["links"][0]["url"], "https://myaccount.google.com/apppasswords")
        before = (self.home.config / "mail.yaml").read_text(encoding="utf-8")
        wrong = self.post("setup", {"name": "mail", "values": {"user": "you@example.com",
                                                               "password": "wxyz wxyz wxyz wxyz"}}, status=400)
        self.assertIn("refused the login", wrong["error"])
        self.assertIn("Nothing was saved", wrong["error"])
        self.assertEqual((KEYCHAIN.items, (self.home.config / "mail.yaml").read_text(encoding="utf-8")), ({}, before))
        done = self.post("setup", {"name": "mail", "values": {"user": "you@example.com", "name": "Jordan Rivera",
                                                              "password": "abcd efgh ijkl mnop",
                                                              "permission": "draft"}})
        self.assertTrue(done["say"].startswith("Signed in as you@example.com"))
        self.assertEqual(KEYCHAIN.items, {("jobagent:imap", "you@example.com"): "abcdefghijklmnop"})
        self.assertEqual({field["key"]: field["value"] for field in done["fields"]}["password"], "stored")
        written = (self.home.config / "mail.yaml").read_text(encoding="utf-8")
        self.assertIn("user: you@example.com", written)
        self.assertIn("permission: draft", written)
        self.assertIn("# the Keychain item with the app password", written, "the template's comments are kept")
        for path in self.home.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"abcdefghijklmnop", path.read_bytes(), f"the password in {path}")
        self.assertNotIn("abcdefghijklmnop", json.dumps(done))

    def test_a_capability_thats_off_has_a_sheet_too(self) -> None:
        sheet = self.get("setup?name=messages")
        self.assertIn("Full Disk Access", sheet["intro"])
        self.assertIn("Privacy_AllFiles", sheet["links"][0]["url"])
        self.assertEqual(sheet["checks"][0]["name"], "messages database")
        self.assertIn("nothing to fill in", self.post("setup", {"name": "messages", "values": {}}, status=400)["error"])
        self.assertTrue(self.get("setup?name=weather")["intro"])
        self.assertEqual(self.call("GET", "/api/app/setup?name=telepathy")[0], 404)


class MemoryAndSettingsTests(AppApiTestCase):
    def test_memory_lists_what_qwen_remembers_and_forgets_on_request(self) -> None:
        note = self.services.memory.add("I prefer aisle seats")
        listed = self.get("memory")
        self.assertEqual((listed["enabled"], listed["learning"], listed["suggestions"]), (True, False, []))
        self.assertEqual([(item["id"], item["text"]) for item in listed["notes"]], [(note.id, "I prefer aisle seats")])
        self.assertEqual(self.post("memory", {"forget": note.id})["say"], "Forgotten.")
        self.assertEqual(self.get("memory")["notes"], [])
        self.post("memory", {"forget": note.id}, status=404)
        self.post("memory", {"suggestion": 1, "accept": True}, status=409)
        self.post("memory", {}, status=400)

    def test_settings_are_listed_and_changed_in_place_keeping_comments(self) -> None:
        listed = {item["key"]: item for item in self.get("settings")["settings"]}
        self.assertEqual(set(listed), {item.key for item in EDITABLE})
        self.assertEqual((listed["voice.wake_threshold"]["value"], listed["gate.ask"]["value"],
                          listed["voice.wake_word"]["value"]), (0.5, [], "off"))
        answer = self.post("settings", {"values": {"voice.wake_threshold": 0.4, "gate.ask": ["message.send", " "],
                                                   "announce.focus": False, "lifecycle.doze_after_minutes": 5}})
        self.assertTrue(answer["restart"])
        saved = load_settings(self.home)
        self.assertEqual((saved.voice.wake_threshold, saved.gate.ask, saved.announce.focus,
                          saved.lifecycle.doze_after_minutes), (0.4, ["message.send"], False, 5))
        text = self.yaml_text()
        self.assertTrue(text.startswith("# The owner's own notes stay where they are.\n"))
        self.assertIn("ask: [message.send]", text)
        self.assertIn("# always ask", text)

    def test_a_change_that_breaks_the_file_or_isnt_allowed_changes_nothing(self) -> None:
        before = self.yaml_text()
        refused = self.post("settings", {"values": {"voice.wake_threshold": 0.3, "announce.quiet_hours": "lunch"}},
                            status=400)
        self.assertIn("quiet_hours", refused["error"])
        self.assertEqual(self.yaml_text(), before, "the first change was undone too")
        for values, said in (({"gate.deny": []}, "can't be changed from the app"),
                             ({"voice.wake_threshold": 0.99}, "from 0.05 to 0.95"),
                             ({"voice.wake_threshold": "high"}, "must be a number"),
                             ({"announce.focus": "yes"}, "on or off"),
                             ({"voice.wake_word": "abracadabra"}, "must be off, qwen_wake_up, hey_jarvis"),
                             ({}, "Send values")):
            with self.subTest(values=values):
                self.assertIn(said, self.post("settings", {"values": values}, status=400)["error"])
        self.assertEqual(self.yaml_text(), before)

    def test_the_gatekeepers_rules_are_added_by_their_words_and_removed_one_by_one(self) -> None:
        answer = self.post("rules", {"text": "always check with me before texting anyone but Mom"})
        self.assertTrue(answer["say"].startswith("From now on, I'll check with you before texting"))
        self.assertEqual([rule["position"] for rule in answer["rules"]], [0])
        self.post("rules", {"text": "always check with me before emailing anyone"})
        self.assertEqual(len(self.get("settings")["rules"]), 2)
        self.assertEqual(self.post("rules", {"remove": 0})["rules"][0]["text"], "Check with you before emailing",
                         "the other one stays")
        self.post("rules", {"remove": 5}, status=404)
        self.post("rules", {"text": "make me a sandwich"}, status=400)


class LocationAndRestartTests(AppApiTestCase):
    def test_the_macs_location_is_kept_privately_and_used_at_once(self) -> None:
        answer = self.post("location", {"latitude": 39.846721, "longitude": -75.711843, "accuracy": 35.4,
                                        "place": "Kennett Square, Pennsylvania"})
        self.assertEqual(answer["place"], "Kennett Square, Pennsylvania")
        kept = json.loads(self.home.location.read_text(encoding="utf-8"))
        self.assertEqual((kept["latitude"], kept["longitude"], kept["accuracy"], kept["source"]),
                         (39.846721, -75.711843, 35, "app"), "exact on the Mac")
        self.assertEqual(stat.S_IMODE(self.home.location.stat().st_mode), 0o600)
        self.assertIn("The Mac is in Kennett Square, Pennsylvania.", self.assistant._context("what's near me?"))
        for bad in ({"latitude": 91, "longitude": 0}, {"latitude": "north", "longitude": 0}, {"latitude": 1}):
            with self.subTest(bad=bad):
                self.post("location", bad, status=400)

    def test_a_restart_is_asked_of_whatever_runs_the_server(self) -> None:
        self.assertIn("can't restart itself", self.post("restart", {}, status=409)["error"])
        stopped = threading.Event()
        self.server.request_stop = stopped.set
        self.assertEqual(self.post("restart", {}), {"restarting": True})
        self.assertTrue(stopped.wait(2), "after the answer has gone out")


class SecurityTests(AppApiTestCase):
    def test_the_apps_api_is_for_this_mac_only_with_the_token(self) -> None:
        status, _ = self.call("GET", "/api/app/summary", host=TAILNET, headers={"X-Forwarded-For": "100.64.0.9"})
        self.assertEqual(status, 403, "never from another device, whatever it sends")
        self.assertEqual(self.call("GET", "/api/app/summary", headers={"X-Assistant-Token": "wrong"})[0], 401)
        self.assertEqual(self.call("POST", "/api/app/restart", {}, headers={"Origin": "https://example.com"})[0], 403)
        self.assertEqual(self.call("GET", "/api/app/nothing")[0], 404)
        self.assertEqual(self.call("GET", "/api/app/restart")[0], 404, "a change is only ever a POST")
        self.server.app_api = None
        self.assertEqual(self.call("GET", "/api/app/summary")[0], 404)


class BuildTests(TempDirTestCase):
    def test_the_voice_server_gets_the_apps_api_and_the_notifier_its_queue(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        home = make_home(self.tmp, SETTINGS.replace("voice:\n", f"voice:\n  port: {port}\n"))
        init_personas(home)
        services = start(home, backends={"local": Streamer()}, builtin={"phone": Phone},
                         notifier=Notifier(desktop=False))
        server = build(services, transcriber=Hears(), speaker=FakeSpeaker())
        server.start()
        self.addCleanup(server.stop)
        self.assertIsInstance(server.app_api, AppApi)
        self.assertIs(services.notifier.app, server.app_api.notices)
        began = time.monotonic()
        server.app_api.summary({})
        self.assertLess(time.monotonic() - began, 0.5, "cheap enough to ask every second")
        self.assertEqual(yaml.safe_load(home.assistant_yaml.read_text(encoding="utf-8"))["voice"]["port"], port)


if __name__ == "__main__":
    unittest.main()
