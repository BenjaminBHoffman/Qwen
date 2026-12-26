"""``qwenbot selftest`` against a real core (stand-in models), a stand-in model server, and a stand-in NOCA whose
terminal controller really runs the commands, in a scratch folder standing in for the workbench's /tmp."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
import itertools
import math
import struct
import wave

from fakes import ROOT, FakeClient, FakeLlama, FakeServer, TempHome, Workbench

from qwenbot import settings as settings_module
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.selftest import SelfTest
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.util.procs import Done

MODELS = ROOT / "macos" / "Qwen" / "Sources" / "QwenKit" / "Models.swift"
PLAYED = "audio: played sentence 3 (Qwen's voice, 2.0 s at 24000 Hz)"


def tone(seconds: float = 1.0, loud: float = 0.4) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(24_000)
        clip.writeframes(b"".join(struct.pack("<h", int(loud * 32767 * math.sin(n / 9)))
                                  for n in range(int(24_000 * seconds))))
    return buffer.getvalue()


def answer(body: dict) -> dict:
    """The model: "Ready." to the self-test's question, and a short or long answer as the Length slider says."""
    system = next((m["content"] for m in body.get("messages", []) if m.get("role") == "system"), "")
    text = "Ready."
    if "all the way to Brief" in system:
        text = "It's an illusion."
    elif "all the way to Thorough" in system:
        text = ("It's an illusion: near the horizon your brain compares the moon with trees and buildings and judges "
                "it farther away, so it reads as bigger, though its size in the sky barely changes.")
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": 2}}


class FakeLookup:
    """The web as the brain sees it: Open-Meteo, ESPN, and SearXNG answering (or not), and Obscura installed."""

    def __init__(self) -> None:
        self.obscura, self.weather_says = "/Users/b/.local/bin/obscura", "New York: 30°F, clear."

    def weather(self, place):
        return self.weather_says

    def scores(self, team="", league=""):
        return "Dallas Cowboys 10, New York Giants 3: Final\n(ESPN's NFL scoreboard)"

    def search(self, query):
        return "- Forecast (https://weather.example): Sunny."


class FakeVoice:
    """The core's speaker: a preview is a tone, or silence (``loud=0``), as speech-server's Kokoro might make."""

    def __init__(self) -> None:
        self.loud = 0.4

    def use(self, **kwargs) -> None:
        pass

    def preview(self, text, *, voice, recording=None, transcript="", timeout=90):
        self.last = text
        return tone(1.5, self.loud)


class SelfTestTests(TempHome):
    def setUp(self):
        super().setUp()
        settings_module.update(self.home, {"noca.workbench_vm": "vm-1", "noca.mac_target": "local"})
        self.bench = Workbench(self.tmp)
        self.voice, self.lookup = FakeVoice(), FakeLookup()
        self.cache = self.home.root / "speech-cache"  # speech-swift's, with Qwen already in its dictionary
        (self.cache / "kokoro").mkdir(parents=True)
        words = {"hello": "həlˈO", "world": "wˈɜɹld", "qwen": "kwˈɛn", **{f"word{n}": "wˈɜɹd" for n in range(4000)}}
        (self.cache / "kokoro" / "us_gold.json").write_text(json.dumps(words), encoding="utf-8")
        self.core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                         noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None,
                         speaker=self.voice)
        self.core.settings.port = 0
        self.core.streams = 1  # the app's audio stream is connected
        self.core.transcriber = SimpleNamespace(  # hears what the voice was last asked to say
            transcribe=lambda body, kind: self.name_heard if "Quen" in getattr(self.voice, "last", "") else self.heard)
        self.heard = "Please remind me to call my sister about the trip on Friday morning."
        self.name_heard = "Hey Gwen, what time is it?"
        self.app_says: str | None = PLAYED  # what the app logs when the core sends it the self-test's sentence
        announce = self.core.events.add

        def add(kind, say, *args, **kwargs):
            event = announce(kind, say, *args, **kwargs)
            if "self-test" in say and self.app_says:
                with open(self.home.logs / "app.log", "a", encoding="utf-8") as log:
                    log.write(f"2026-12-24T18:00:00-05:00 {self.app_says}\n")
            return event

        self.core.events.add = add
        self.home.new_token()
        self.server = api.build(self.core)
        self.server.start()
        self.llama = FakeLlama(answer)
        self.said: list[str] = []

    def tearDown(self):
        self.server.stop()
        self.llama.close()
        super().tearDown()

    def selftest(self, **options) -> SelfTest:
        defaults = {"out": self.said.append, "noca": Noca("noca", runner=self.bench.noca),
                    "runner": self.bench.multipass, "models_swift": MODELS,
                    "core_url": f"http://127.0.0.1:{self.server.port}",
                    "gateway_url": f"http://127.0.0.1:{self.llama.port}", "sleep": lambda seconds: None,
                    "clock": itertools.count(0, 1).__next__, "lookup": self.lookup, "speech_cache": self.cache}
        return SelfTest(self.home, **{**defaults, **options})

    def lines(self, mark: str) -> list[str]:
        return [line.strip() for line in self.said if line.strip().startswith(mark)]

    def test_everything_working_reports_every_part_ok_and_tidies_up(self):
        self.assertEqual(self.selftest().run(), 0)
        names = [line.split(":")[0][5:] for line in self.lines("ok")]
        self.assertEqual(names, ["Qwen's core", "What the app reads", "Who Qwen answers", "Brain core (Qwen4)",
                                 "The Customize sliders, on Qwen4", "Orchestration core (Glimmer)", "Qwen's voice",
                                 "Speech recognition (Qwen's own voice, through the recognizer)",
                                 "Saying its own name", "Hearing its own name (said in Qwen's voice)",
                                 "This Mac's speakers",
                                 "Qwen speaking through the app", "Looking things up (weather, scores, the web)",
                                 "Pages drawn by JavaScript (Obscura)", "Colima (Docker, where NOCA's sandboxes run)",
                                 "Workbench VM", "NOCA's services on the workbench",
                                 "A command in the workbench, through NOCA",
                                 "Files in the workbench (written, then read back)",
                                 "Copying from the workbench to the Mac (delivery)", "The workbench's coding tools",
                                 "Building and testing in the workbench",
                                 "A long command (run in the background, then polled)",
                                 "NOCA's router, from the sandbox", "This Mac, as a NOCA target", "The Qwen app"])
        self.assertIn("Everything Qwen uses works.", self.said[-1])
        self.assertTrue(any("3 words at Brief, 33 at Thorough" in line for line in self.said))
        self.assertTrue(any("all 8 answers decode as the app expects" in line for line in self.said))
        self.assertTrue(any("1.5 s of speech at 24000 Hz" in line for line in self.said))
        self.assertTrue(any("played it on MacBook Pro Speakers" in line for line in self.said))
        self.assertEqual(len(self.bench.played), 1)
        self.assertTrue(any('answered in' in line and '"Ready."' in line for line in self.said))
        self.assertTrue(any('answered in 1.0 s' in line for line in self.said))  # a decimal under ten seconds
        self.assertEqual(self.llama.bodies[-1].get("reasoning_effort"), "low")  # Glimmer: an answer, not thinking
        self.assertTrue(any("4 CPUs, 4 GB of memory, 40 GB of disk" in line for line in self.said))
        self.assertTrue(any("ran as " in line and " on Linux" in line for line in self.said))
        self.assertFalse((self.bench.tmp / "qwen-selftest").exists(), "the workbench's scratch folder is removed")
        self.assertEqual([line[5:].split(":")[0] for line in self.lines("note")],
                         ["Speech on the Neural Engine"])  # nothing answers on speech-server's port here

    def test_a_brain_that_ignores_the_sliders_is_a_fix_and_shows_both_answers(self):
        self.llama.reply = lambda body: {"choices": [{"message": {"content": "The moon is big."},
                                                      "finish_reason": "stop"}]}
        self.selftest(quick=False).run()
        self.assertTrue(self.lines("FIX  The Customize sliders, on Qwen4: 4 words at Brief, 4 at Thorough: the "
                                   "slider didn't change the answer"))
        self.assertTrue(any('Brief: "The moon is big."' in line for line in self.said))
        sent = next(b for b in self.llama.bodies if b["messages"][0]["role"] == "system")["messages"][0]["content"]
        self.assertIn("Length: all the way to Brief (one short sentence, always).", sent)

    def test_without_the_core_the_workbench_is_still_checked(self):
        self.server.stop()
        failures = self.selftest(core_url="http://127.0.0.1:9").run()
        self.assertGreaterEqual(failures, 1)
        self.assertTrue(self.lines("FIX  Qwen's core: not running"))
        self.assertFalse(any("Brain core" in line for line in self.said))
        self.assertTrue(any("ran as " in line for line in self.lines("ok")))

    def test_nocas_answers_in_unexpected_shapes_are_shown_for_fixing(self):
        self.bench.read_shape, self.bench.finishes, self.bench.services = "odd", False, "degraded"
        self.assertEqual(self.selftest(quick=False).run(), 1)
        services = next(line for line in self.said if "NOCA's services on the workbench" in line)
        self.assertIn("ok   NOCA's services on the workbench: degraded: desktop capture is off", services)
        files = next(line for line in self.said if "Files in the workbench" in line)
        self.assertIn("through cat", files)
        self.assertTrue(any("NOCA's /file/read answer had ['text']" in line for line in self.said))
        self.assertTrue(self.lines("FIX  A long command"))
        self.assertTrue(any("the last poll had ['status']" in line for line in self.said))

    def test_stopped_services_are_a_fix_and_skip_the_commands(self):
        self.bench.services = "stopped"
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  NOCA's services on the workbench: stopped"))
        self.assertFalse(any(command[:2] == ["task", "send"] for command in self.bench.seen))

    def test_a_field_the_app_needs_but_the_core_doesnt_send_is_named(self):
        swift = self.tmp / "Models.swift"
        swift.write_text(MODELS.read_text().replace("    public var corner: String\n",
                                                    "    public var corner: String\n    public var weather: String\n"))
        self.selftest(models_swift=swift, quick=True).run()
        self.assertTrue(self.lines("FIX  What the app reads: 1 field(s) the app can't read"))
        self.assertTrue(any("/api/summary.weather: missing, and the app needs it" in line for line in self.said))

    def test_a_gateway_that_isnt_answering_says_to_open_the_app(self):
        self.selftest(gateway_url="http://127.0.0.1:9").run()
        fixes = self.lines("FIX  Brain core") + self.lines("FIX  Orchestration core")
        self.assertEqual(len(fixes), 2)
        self.assertTrue(all("the model gateway isn't answering" in line for line in fixes))
        self.assertIn("-> Open the Qwen app; the gateway is part of its core.", [line.strip() for line in self.said])

    def test_colima_not_running_is_a_fix_and_skips_the_workbench(self):
        def stopped(args, **kwargs):
            if args[0].endswith("colima"):
                return Done(1, "", 'level=fatal msg="colima is not running"\n')
            return self.bench.multipass(args, **kwargs)

        self.selftest(runner=stopped, quick=True).run()
        self.assertTrue(self.lines('FIX  Colima (Docker, where NOCA\'s sandboxes run): level=fatal msg="colima is not'))
        self.assertFalse(any("Workbench VM" in line for line in self.said))

    def test_a_silent_voice_is_a_fix_and_isnt_played(self):
        self.voice.loud = 0
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Qwen's voice: the speech engine made 1.5 s of silence"))
        self.assertEqual(self.bench.played, [])

    def test_an_app_that_isnt_connected_is_named(self):
        self.core.streams = 0
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Qwen speaking through the app: The app isn't connected to the core's audio"))

    def test_an_app_that_couldnt_play_shows_why(self):
        self.app_says = "audio: sentence 3 not played: the engine couldn't start (error -10868)"
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Qwen speaking through the app: the app couldn't play it"))
        self.assertTrue(any("error -10868" in line for line in self.said))

    def test_an_app_that_logs_nothing_says_so(self):
        self.app_says = None
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Qwen speaking through the app: the app didn't say it played it"))
        self.assertTrue(any("wrote nothing to ~/qwen-home/data/logs/app.log" in line for line in self.said))

    def test_missing_coding_tools_are_named_with_the_fix(self):
        self.bench.tools_missing = ["cargo", "gh"]
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  The workbench's coding tools: missing cargo, gh"))
        self.assertTrue(any("qwenbot noca equip" in line for line in self.said))

    def test_each_language_is_built_and_tested_in_the_workbench(self):
        self.selftest(quick=False).run()
        self.assertTrue(any("Python, Node v26.4.1, Go, Rust, Java, and Docker each built and tested" in line
                            for line in self.lines("ok")))
        self.bench.builds_failing = ["rust", "docker"]
        self.said.clear()
        self.selftest(quick=False).run()
        self.assertTrue(self.lines("FIX  Building and testing in the workbench: Rust, Docker didn't build or test"))
        self.assertTrue(any("qwenbot noca equip" in line for line in self.said))

    def test_a_lookup_that_doesnt_answer_is_named(self):
        self.lookup.weather_says = "Error: Open-Meteo didn't answer; try again in a moment."
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Looking things up (weather, scores, the web): no answer from weather"))

    def test_without_obscura_it_is_a_note_not_a_fix(self):
        self.lookup.obscura = ""
        self.assertEqual(self.selftest(quick=True).run(), 0)
        self.assertTrue(self.lines("note Pages drawn by JavaScript (Obscura): not installed"))

    def test_a_recognizer_that_mishears_clean_speech_is_a_fix_and_says_so(self):
        self.heard = "Please remind me to fall my sister a bout the trip on fried a morning."
        self.selftest(quick=True).run()
        self.assertTrue(self.lines("FIX  Speech recognition (Qwen's own voice, through the recognizer)"))

    def test_accurate_recognition_points_at_the_microphone_and_the_room(self):
        self.selftest(quick=True).run()
        self.assertTrue(any("100% of the words right" in line and "come from the microphone" in line
                            for line in self.said))

    def test_a_name_recognition_mishears_is_a_fix_with_the_way_to_teach_it(self):
        self.name_heard = "Hey Owen, what time is it?"
        self.selftest(quick=True).run()
        self.assertTrue(self.lines('FIX  Hearing its own name (said in Qwen\'s voice): recognition heard "Hey Owen'))
        self.assertTrue(any("qwenbot voice name" in line for line in self.said))  # the way to put it right

