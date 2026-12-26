"""Listening sounds (decision 50): now and then a soft "uh-huh" in the persona's voice while the owner thinks aloud;
and Glimmer leaving memory soon after the work ends (decision 51)."""

from __future__ import annotations

import io
import threading
import time
import unittest
import wave
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Hearing, Server, Socket
from test_models import NORMAL, make_specs
from test_patience import frame

from qwenbot.models import catalog
from qwenbot.models.scheduler import Scheduler
from qwenbot.noca.cli import Noca
from qwenbot.server.core import LISTENING_SOUNDS, Core
from qwenbot.settings import Settings, SettingsError, render
from qwenbot.util.procs import Done
from qwenbot.voice.stream import CUE_AFTER_MS, CUE_EVERY_SECONDS, FRAME_MS, AudioSession


def wav(seconds: float = 0.4, value: int = 8000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(24000)
        clip.writeframes(value.to_bytes(2, "little", signed=True) * int(24000 * seconds))
    return buffer.getvalue()


class CueServer(Server):
    def __init__(self) -> None:
        super().__init__()
        self.settings.voice.listening_sounds = True
        self.made = 0
        self.unsure = True  # Smart Turn thinks the owner isn't finished at every pause
        self.smart_turn_ready = True

    def cue_audio(self):
        self.made += 1
        return wav()

    def seconds_of(self, audio):
        return 0.4

    def turn_probability(self, pcm16):
        return 0.1 if self.unsure else 0.9


class ListeningSoundTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = CueServer(), Socket()
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("so I was thinking we could"))
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset({"pause", "cue"})
        self.session._listen_until = self.now[0] + 60  # in a conversation with Qwen
        for _ in range(300 // FRAME_MS):
            self.session._frame(frame(0.0))

    def think_aloud(self, speech_ms: int, pause_ms: int = 800) -> None:
        for _ in range(speech_ms // FRAME_MS):
            self.session._frame(frame(0.2))
        for _ in range(pause_ms // FRAME_MS):
            self.session._frame(frame(0.0))

    def cues(self) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == "cue"]

    def test_a_long_turn_paused_mid_thought_gets_a_soft_uh_huh_with_its_wav(self):
        self.think_aloud(CUE_AFTER_MS + 200)
        self.assertEqual(self.cues(), [{"type": "cue", "id": 0, "audio": True}])
        after = self.socket.sent[self.socket.sent.index(self.cues()[0]) + 1]
        self.assertTrue(isinstance(after, bytes) and after[:4] == b"RIFF")  # its WAV follows at once
        self.assertFalse(self.session._busy_speaking())  # it isn't Qwen speaking: nothing to talk over

    def test_not_in_a_short_turn_not_twice_in_a_row_and_not_without_the_app_or_the_setting(self):
        self.think_aloud(1000)
        self.assertEqual(self.cues(), [])  # too short a turn so far
        self.think_aloud(CUE_AFTER_MS)
        self.think_aloud(1000)
        self.assertEqual(len(self.cues()), 1)  # one, then quiet for a while
        self.now[0] += CUE_EVERY_SECONDS + 1
        self.think_aloud(1000)
        self.assertEqual(len(self.cues()), 2)
        self.session._features = frozenset({"pause"})
        self.now[0] += CUE_EVERY_SECONDS + 1
        self.think_aloud(1000)
        self.server.settings.voice.listening_sounds = False
        self.session._features = frozenset({"pause", "cue"})
        self.now[0] += CUE_EVERY_SECONDS + 1
        self.think_aloud(1000)
        self.assertEqual(len(self.cues()), 2)

    def test_not_for_speech_that_isnt_for_qwen(self):
        self.session._listen_until = 0.0
        self.think_aloud(CUE_AFTER_MS + 200)
        self.assertEqual(self.cues(), [])

    def test_its_played_report_isnt_taken_for_one_of_qwens_sentences(self):
        self.session._sentence, self.session._played, self.session._playing_until = 4, 3, self.now[0] + 2
        self.session._control(b'{"type": "played", "id": 0}')
        self.assertEqual((self.session._played, self.session._playing_until), (3, self.now[0] + 2))


class Speaker:
    def __init__(self) -> None:
        self.said: list[str] = []

    def use(self, **options) -> None:
        pass

    def wav(self, text: str) -> bytes:
        self.said.append(text)
        return wav(value=20000)


class CoreCueTests(TempHome):
    def test_they_are_made_once_in_the_background_quieter_and_again_for_a_new_persona(self):
        speaker = Speaker()
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=speaker)
        self.assertIsNone(core.cue_audio())  # being made: the stream doesn't wait
        deadline = time.monotonic() + 5
        while core.cue_audio() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        cue = core.cue_audio()
        self.assertIsNotNone(cue)
        self.assertEqual(speaker.said, list(LISTENING_SOUNDS))  # each once, in the persona's own voice
        with wave.open(io.BytesIO(cue)) as clip:
            loudest = max(abs(int.from_bytes(clip.readframes(1), "little", signed=True)) for _ in range(5))
        self.assertLess(loudest, 20000)  # softer than its speech
        core.use_persona(core.settings.persona, save=False)
        self.assertIsNotNone(core.cue_audio())  # the same voice again (a new conversation): kept
        core.personas.save({"name": "Jarvis", "personality": "Formal.", "voice": {"builtin": "bm_george"}}, new=True)
        core.use_persona("jarvis", save=False)
        self.assertIsNone(core.cue_audio())  # another voice: the old ones are gone, made again


class GlimmerIdleTests(TempHome):
    def scheduler(self, keep):
        clock = [0.0]
        scheduler = Scheduler(make_specs(self.home), {r: FakeServer(r) for r in catalog.ROLES}, budget_gb=46.0,
                              pressure=lambda: NORMAL, resident=lambda pid: None, clock=lambda: clock[0],
                              presence="awake")
        scheduler.idle_after, scheduler.keep = {"orchestrator": 180.0, "coder": 180.0}, keep
        scheduler.release(scheduler.acquire("brain"))
        scheduler.release(scheduler.acquire("orchestrator"))
        return scheduler, clock

    def test_with_no_project_glimmer_unloads_minutes_after_its_last_request(self):
        scheduler, clock = self.scheduler(lambda role: False)
        clock[0] = 179
        self.assertEqual(scheduler.tick(), [])
        clock[0] = 181
        self.assertEqual(scheduler.tick(), ["orchestrator"])  # the brain, talking, stays

    def test_a_running_project_keeps_it_however_long_it_sits_idle(self):
        running = [True]
        scheduler, clock = self.scheduler(lambda role: role != "brain" and running[0])
        clock[0] = 3000
        self.assertNotIn("orchestrator", scheduler.tick())  # (the brain has its own ten idle minutes)
        running[0] = False
        self.assertEqual(scheduler.tick(), ["orchestrator"])

    def test_a_failing_question_doesnt_stop_housekeeping(self):
        def broken(role):
            raise RuntimeError("no runner")

        scheduler, clock = self.scheduler(broken)
        clock[0] = 181
        self.assertEqual(scheduler.tick(), ["orchestrator"])

    def test_the_core_wires_it_to_the_runner_and_the_setting(self):
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.assertEqual(core.scheduler.idle_after["orchestrator"], 180.0)
        self.assertFalse(core.scheduler.keep("orchestrator"))  # no project
        core.runner._current = ("p1", threading.Event())
        self.assertTrue(core.scheduler.keep("orchestrator"))
        self.assertFalse(core.scheduler.keep("brain"))


class SettingTests(unittest.TestCase):
    def test_defaults_and_ranges(self):
        settings = Settings()
        self.assertFalse(settings.voice.listening_sounds)  # a trial, off unless asked for (decision 52)
        self.assertEqual(settings.models.orchestrator_idle_minutes, 3.0)
        text = render(settings)
        self.assertIn("listening_sounds: false", text)
        self.assertIn("orchestrator_idle_minutes: 3", text)
        for value in (0, 500):
            bad = Settings()
            bad.models.orchestrator_idle_minutes = value
            with self.assertRaises(SettingsError):
                bad.check()


if __name__ == "__main__":
    unittest.main()
