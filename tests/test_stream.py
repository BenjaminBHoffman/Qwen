"""The core's audio stream (Q-CONV1, Q-CONV6, Q-APP4, Q-APP6, Q-RISK10): phase Q6b. Audio in at the app's own rate,
turns found by the core, recognition as the audio arrives, the streaming brain, and Qwen's voice back, sentence by
sentence; talking over Qwen stops it. End to end with stand-in recognition, model, and speech."""

from __future__ import annotations

import http.client
import itertools
import json
import math
import threading
import time
import types
import unittest
from array import array
from pathlib import Path
from typing import Any

from assistant.core.announce import Announcement, Announcer
from assistant.core.artifacts import Artifacts
from assistant.core.lifecycle import Lifecycle
from assistant.core.remote import Devices
from assistant.core.services import start
from assistant.voice import wsproto
from assistant.voice.assistant import Assistant
from assistant.voice.server import VoiceServer, VoiceSettings
from assistant.voice.speech import ParakeetStream, ParakeetTranscriber, TurnAudio
from assistant.voice.stream import FRAME_BYTES, AudioSession, Resampler, TurnDetector, level
from assistant.voice.wsproto import TEXT
from tests.helpers import TempDirTestCase, make_home
from tests.test_assistant import RecordingNotifier
from tests.test_conversation import TEXTS, Phone, Streamer, call
from tests.test_lifecycle import Clock
from tests.voice_fakes import FakeSpeaker

TAILNET = "mac.tail1234.ts.net"
LOUD = 0.17


def tone(seconds: float, rate: int = 16_000, loudness: int = 8000) -> bytes:
    return array("h", (int(loudness * math.sin(2 * math.pi * 300 * index / rate))
                       for index in range(int(seconds * rate)))).tobytes()


def quiet(seconds: float, rate: int = 16_000) -> bytes:
    return bytes(int(seconds * rate) * 2)


class ResamplerTests(unittest.TestCase):
    def test_audio_at_the_apps_rate_becomes_16_khz_mono_however_its_cut(self) -> None:
        sine = tone(0.5, rate=48_000)
        whole = Resampler(48_000).convert(sine)
        pieces = Resampler(48_000)
        cut = b"".join(pieces.convert(sine[start:end]) for start, end in ((0, 999), (999, 20_001), (20_001, len(sine))))
        self.assertEqual((len(whole) // 2, cut), (8000, whole), "the same, however the messages fall")
        samples = array("h")
        samples.frombytes(whole)
        crossings = sum(1 for a, b in itertools.pairwise(samples) if (a < 0) != (b < 0))
        self.assertAlmostEqual(crossings / 2 / 0.5, 300, delta=5)
        self.assertAlmostEqual(level(whole[:FRAME_BYTES]), level(tone(0.02)), delta=0.01)
        floats = array("f", [0.25, 0.75] * 4410).tobytes()
        mixed = Resampler(44_100, "f32le", 2).convert(floats)
        self.assertEqual(len(mixed) // 2, 1600)
        self.assertEqual(set(array("h", mixed)[10:20]), {round(0.5 * 32767)}, "two channels mixed to one")
        self.assertEqual(Resampler(16_000).convert(tone(0.1)), tone(0.1), "16 kHz passes through")

    def test_what_isnt_a_microphones_format_is_refused(self) -> None:
        for rate, fmt, channels in ((4000, "s16le", 1), (48_000, "mp3", 1), (48_000, "s16le", 6)):
            with self.subTest(rate=rate, fmt=fmt, channels=channels), self.assertRaises(ValueError):
                Resampler(rate, fmt, channels)


class TurnDetectorTests(unittest.TestCase):
    def frames(self, detector: TurnDetector, loudness: float, milliseconds: int, **options: Any) -> list[str]:
        return [detector.frame(loudness, **options) for _ in range(milliseconds // 20)]

    def test_a_turn_starts_after_60_ms_of_speech_and_ends_after_quiet_that_adapts(self) -> None:
        detector = TurnDetector()
        self.assertEqual(set(self.frames(detector, 0.002, 500)), {""})
        self.assertEqual(self.frames(detector, LOUD, 60), ["", "", "start"])
        self.frames(detector, LOUD, 400)
        events = self.frames(detector, 0.002, 2000)
        self.assertEqual(events.index("end") * 20 + 20, 600, "after a short answer: 550 ms, and a little more")
        long_turn = TurnDetector()
        self.frames(long_turn, 0.002, 500)
        self.frames(long_turn, LOUD, 60)
        self.frames(long_turn, LOUD, 4000)
        self.assertEqual(self.frames(long_turn, 0.002, 2000).index("end") * 20 + 20, 960, "after a long one, longer")

    def test_words_that_end_mid_thought_wait_the_longest(self) -> None:
        detector = TurnDetector()
        self.frames(detector, LOUD, 460)
        self.assertEqual(detector.quiet_needed("remind me to call the bank and"), 1000)
        self.assertEqual(detector.quiet_needed("remind me to call the bank, um"), 1000)
        self.assertLess(detector.quiet_needed("remind me to call the bank."), 1000)
        self.assertLess(detector.quiet_needed("what's the weather"), 1000)

    def test_a_turn_lasts_thirty_seconds_at_most(self) -> None:
        detector = TurnDetector()
        self.frames(detector, 0.002, 500)
        events = self.frames(detector, LOUD, 31_000)
        self.assertEqual(events.index("end") * 20 + 20, 30_000)
        self.assertEqual(events.count("start"), 2, "and someone still talking starts the next turn")

    def test_the_room_is_measured_first_and_speech_then_doesnt_deafen_it(self) -> None:
        detector = TurnDetector()
        self.assertEqual(set(self.frames(detector, LOUD, 300)), {""}, "no turn while it measures the room")
        self.assertAlmostEqual(detector.noise, 0.033, "the quietest of it, and no more than a room's noise")
        self.assertIn("start", self.frames(detector, LOUD, 100), "so speech still starts a turn")

    def test_talking_over_qwen_needs_more_than_its_echo(self) -> None:
        detector = TurnDetector()
        self.frames(detector, 0.002, 500)
        echo = detector.threshold() * 1.5
        self.assertEqual(set(self.frames(detector, echo, 600, guarded=True)), {""}, "below the higher bar")
        events = self.frames(detector, LOUD, 120, guarded=True)
        self.assertEqual(events, ["", "", "", "", "", "start"], "120 ms of real speech")

    def test_the_noise_floor_follows_the_room(self) -> None:
        detector = TurnDetector()
        self.frames(detector, 0.02, 3000)
        self.assertEqual(set(self.frames(detector, 0.04, 200)), {""}, "a louder room raises the bar")
        self.assertIn("start", self.frames(detector, LOUD, 100))


class Fakes:
    """A Parakeet model whose streaming mode records the thread every call ran on."""

    def __init__(self) -> None:
        self.threads: list[tuple[str, str]] = []
        self.exited = 0
        self.fed: list[bytes] = []

    def transcribe_stream(self, context_size: tuple[int, int]) -> Any:
        owner = self

        class Stream:
            def __init__(self) -> None:
                self.result = types.SimpleNamespace(text="")

            def __enter__(self) -> Any:
                owner.threads.append(("enter", threading.current_thread().name))
                return self

            def __exit__(self, *exc: object) -> None:
                owner.threads.append(("exit", threading.current_thread().name))
                owner.exited += 1

            def add_audio(self, samples: bytes) -> None:
                owner.threads.append(("add", threading.current_thread().name))
                owner.fed.append(samples)
                self.result.text = " ".join(["word"] * len(owner.fed))

        return Stream()


class RecognitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.model = Fakes()
        self.engine = ParakeetTranscriber("mlx-community/parakeet-tdt-0.6b-v3")
        self.engine._load = lambda: self.model
        self.addCleanup(setattr, ParakeetStream, "samples", ParakeetStream.samples)
        ParakeetStream.samples = staticmethod(lambda pcm: pcm)

    def test_parakeet_hears_as_the_audio_arrives_every_call_on_its_own_thread(self) -> None:
        hearing = self.engine.listen()
        self.assertIsInstance(hearing, ParakeetStream)
        hearing.add(quiet(0.2))
        hearing.add(quiet(0.4))
        deadline = time.monotonic() + 5
        while not hearing.partial() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(hearing.partial(), "word", "half a second sent, without waiting for the rest")
        hearing.add(quiet(0.1))
        self.assertEqual(hearing.finish(), "word word", "the rest goes in at the end")
        self.assertEqual(len({name for _, name in self.model.threads}), 1, "MLX's own thread, every time")
        self.assertEqual(([kind for kind, _ in self.model.threads][::3], self.model.exited), (["enter", "exit"], 1))
        self.assertEqual(b"".join(self.model.fed), quiet(0.7))

    def test_a_cancelled_turn_lets_go_of_the_stream(self) -> None:
        hearing = self.engine.listen()
        hearing.add(quiet(0.6))
        hearing.cancel()
        self.engine.call(lambda: None)
        self.assertEqual(self.model.exited, 1)

    def test_an_engine_without_streaming_hears_the_whole_turn(self) -> None:
        self.engine._load = lambda: types.SimpleNamespace(transcribe=lambda path: types.SimpleNamespace(text=" hi "))
        hearing = self.engine.listen()
        self.assertIsInstance(hearing, TurnAudio)
        hearing.add(tone(0.3))
        self.assertEqual(hearing.finish(), "hi")


class Hears:
    """Speech recognition as the audio stream uses it: a session per turn, whose words come from ``said``."""

    available = True

    def __init__(self) -> None:
        self.said: list[str] = []
        self.turns: list[int] = []

    def listen(self) -> Any:
        owner = self

        class Session:
            def __init__(self) -> None:
                self.audio = bytearray()

            def add(self, pcm: bytes) -> None:
                self.audio += pcm

            def partial(self) -> str:
                return ""

            def finish(self) -> str:
                owner.turns.append(len(self.audio))
                return owner.said.pop(0) if owner.said else ""

            def cancel(self) -> None:
                self.audio.clear()

        return Session()

    def transcribe(self, audio: bytes, content_type: str) -> str:
        return ""


class App:
    """The Mac app's side of the stream: sends audio in 20 ms messages, and keeps what comes back, with when."""

    def __init__(self, server: VoiceServer, *, rate: int = 16_000, fmt: str = "s16le", channels: int = 1) -> None:
        self.socket = wsproto.connect(f"ws://127.0.0.1:{server.port}/api/stream",
                                      headers={"X-Assistant-Token": server.token})
        self.messages: list[tuple[float, Any]] = []
        self._changed = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        self.socket.send_json({"type": "hello", "rate": rate, "format": fmt, "channels": channels})

    def _read(self) -> None:
        while (message := self.socket.receive()) is not None:
            kind, payload = message
            with self._changed:
                self.messages.append((time.monotonic(), json.loads(payload) if kind == TEXT else payload))
                self._changed.notify_all()

    def send(self, pcm: bytes, *, paced: bool = False, size: int = FRAME_BYTES) -> float:
        """Send ``pcm``; returns when its last message went."""
        for start_at in range(0, len(pcm), size):
            self.socket.send_bytes(pcm[start_at:start_at + size])
            if paced:
                time.sleep(size / 32_000)
        return time.monotonic()

    def wait(self, wanted: str, *, after: float = 0.0, seconds: float = 10, **fields: Any) -> tuple[float, Any]:
        """The first message of type ``wanted`` (or "audio") with these fields, at or after ``after``."""
        deadline = time.monotonic() + seconds
        with self._changed:
            while True:
                for at, item in self.messages:
                    kind = "audio" if isinstance(item, bytes) else item.get("type")
                    if at >= after and kind == wanted and all(item.get(k) == v for k, v in fields.items()):
                        return at, item
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"Waited {seconds:g} s for {wanted} {fields or ''}; got {self.kinds()}")
                self._changed.wait(left)

    def kinds(self) -> list[str]:
        with self._changed:
            return ["audio" if isinstance(item, bytes) else str(item.get("type")) for _, item in self.messages]

    def said(self) -> list[str]:
        with self._changed:
            return [item["text"] for _, item in self.messages if isinstance(item, dict) and item.get("type") == "say"]


class StreamTestCase(TempDirTestCase):
    settings = ("plugins: [phone]\nbrain:\n  model: local/qwen4\nnotify:\n  desktop: false\ntelemetry:\n"
                "  enabled: false\n")

    def setUp(self) -> None:
        super().setUp()
        Phone.delay, Phone.confidences = 0.0, []
        self.model = Streamer()
        self.services = start(make_home(self.tmp, self.settings), backends={"local": self.model},
                              builtin={"phone": Phone}, notifier=RecordingNotifier())
        self.assistant = Assistant(self.services)
        self.hears, self.speaker = Hears(), FakeSpeaker()
        self.server = self.serve()

    def serve(self, lifecycle: Lifecycle | None = None) -> VoiceServer:
        server = VoiceServer(self.assistant, settings=VoiceSettings(port=0, tailnet_host=TAILNET),
                             devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"),
                             artifacts=Artifacts(self.tmp / "artifacts"), state_path=self.tmp / "voice.json",
                             transcriber=self.hears, speaker=self.speaker, lifecycle=lifecycle)
        server.start()
        self.addCleanup(server.stop)
        return server

    def app(self, **options: Any) -> App:
        app = App(self.server, **options)
        self.addCleanup(app.socket.close)
        app.wait("ready")
        return app

    def ask(self, app: App, said: str, *, seconds: float = 0.6, paced: bool = False) -> float:
        """Say ``said`` for ``seconds``, then nothing; returns when the last sound went."""
        self.hears.said.append(said)
        app.send(quiet(0.3), paced=paced)
        ended = app.send(tone(seconds), paced=paced)
        app.send(quiet(1.2), paced=paced)
        return ended


class AudioStreamTests(StreamTestCase):
    def test_a_lookup_is_heard_answered_in_the_same_turn_and_voiced_sentence_by_sentence(self) -> None:
        self.model.rounds = [[call("phone__read")], ["Sam's running late. ", "He texted at 3:10."]]
        app = self.app()
        self.ask(app, "what did Sam text me?")
        app.wait("done")
        kinds = app.kinds()
        self.assertEqual(kinds[:5], ["ready", "state", "state", "heard", "state"], "listening, hearing, then thinking")
        self.assertEqual(kinds[-6:], ["state", "say", "audio", "say", "audio", "done"], "speaking, then the voice")
        _at, heard = app.wait("heard", final=True)
        self.assertEqual(heard["text"], "what did Sam text me?")
        self.assertEqual((app.said(), [text for text, _ in self.speaker.calls]),
                         (["Sam's running late.", "He texted at 3:10."],) * 2)
        _at, audio = app.wait("audio")
        self.assertEqual(audio[:4], b"RIFF")
        self.assertEqual(self.hears.turns[0], (15 + 27 + 31) * FRAME_BYTES,
                         "300 ms from before it, the rest of the speech, and the quiet that ended it")

    def test_a_follow_up_uses_what_the_lookup_found(self) -> None:
        self.model.rounds = [[call("phone__read")], ["Sam's running late."], ["That was at 3:10."]]
        app = self.app()
        self.ask(app, "what did Sam text me?")
        first_done, _ = app.wait("done")
        self.ask(app, "what time was that again?")
        app.wait("done", after=first_done + 0.001)
        self.assertEqual(app.said()[-1], "That was at 3:10.")
        self.assertIn(TEXTS, [turn.content.split("\n")[-1] for turn in self.model.requests[-1].turns])

    def test_talking_over_qwen_stops_it_at_once_and_is_the_next_turn(self) -> None:
        self.model.rounds = [["One. ", *([0.25, "And more. "] * 20)], ["Okay, I'll stop."]]
        app = self.app()
        self.ask(app, "count for me")
        app.wait("audio")
        began = time.monotonic()
        self.hears.said.append("that's enough")
        app.send(tone(0.3), paced=True)
        stopped, _ = app.wait("stop")
        self.assertLess(stopped - began, 0.3, "Q-CONV6: within about 200 ms of the owner starting to talk")
        app.send(quiet(1.2))
        app.wait("heard", final=True, text="that's enough")
        app.wait("say", text="Okay, I'll stop.")
        self.assertLess(app.said().count("And more."), 3, "the first turn stopped where it was")
        self.assertGreaterEqual(self.model.closed, 1)

    def test_the_stop_button_stops_qwen_too(self) -> None:
        self.model.rounds = [["One. ", *([0.25, "And more. "] * 20)]]
        app = self.app()
        self.ask(app, "count for me")
        app.wait("audio")
        app.socket.send_json({"type": "stop"})
        app.wait("stop")
        time.sleep(0.6)
        self.assertLess(app.said().count("And more."), 3)

    def test_a_typed_request_on_the_channel_is_answered_the_same_way(self) -> None:
        self.model.rounds = [["It's sunny."]]
        app = self.app()
        app.socket.send_json({"type": "text", "text": "what's it like out?"})
        app.wait("say", text="It's sunny.")
        self.assertEqual(self.hears.turns, [], "nothing to recognize")

    def test_latency_from_the_end_of_speech_to_qwens_voice_is_within_the_target(self) -> None:
        self.model.rounds = [["It's 41 degrees and raining. ", "Bring an umbrella."]]
        app = self.app()
        ended = self.ask(app, "what's the weather", paced=True)
        voiced, _ = app.wait("audio")
        latency = voiced - ended
        print(f"\n  end of speech to Qwen's voice on the stream, with stand-ins: {latency * 1000:.0f} ms", end=" ")
        self.assertLess(latency, 1.0, "Q-CONV1: about a second, the end-of-turn wait included")


class AwakeTests(StreamTestCase):
    def test_speech_in_the_room_doesnt_wake_a_dozing_qwen(self) -> None:
        life = Lifecycle(clock=Clock())
        self.server = self.serve(life)
        app = self.app()
        app.wait("state", state=life.state)
        app.send(tone(0.6) + quiet(1.2))
        time.sleep(0.3)
        self.assertEqual((self.hears.turns, life.state), ([], "dozing"))
        life.interaction("the Wake button")
        self.hears.said.append("hello")
        self.model.rounds = [["Hi."]]
        app.send(quiet(0.3) + tone(0.6) + quiet(1.2))
        app.wait("say", text="Hi.")

    def test_a_long_request_is_confirmed_and_queued(self) -> None:
        life = Lifecycle(clock=Clock())
        life.interaction("the Mac")
        self.server = self.serve(life)
        self.services.lifecycle = life
        self.services.executor = types.SimpleNamespace(kick=lambda: None)
        goal = "research the best standing desks and email me a summary"
        self.model.rounds = [[call("task", {"goal": goal, "confidence": 0.9})]]
        app = self.app()
        self.ask(app, goal)
        app.wait("done")
        self.assertTrue(app.said()[0].startswith("I've queued that as task 1, to start once we're done talking."))
        self.assertEqual(getattr(self.services.taskstore.get(1), "deferred", None), True)


class AppStreamTests(StreamTestCase):
    """What the Mac app hears on the stream without sending audio (Q7): the lifecycle's changes, and announcements,
    said on the stream and reported to the announcer as a window reports them (Q-NOTE1 to Q-NOTE3)."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(setattr, AudioSession, "watch_every", AudioSession.watch_every)
        AudioSession.watch_every = 0.05
        self.notified: list[str] = []

    def announcer(self, *, listen: float = 1.0) -> Announcer:
        def notify(_title: str, message: str, **_more: Any) -> list[str]:
            self.notified.append(message)
            return []

        announcer = Announcer(push=lambda say, show, **more: self.server.push(say, show, **more).id, notify=notify,
                              listen_seconds=listen, deliver_seconds=3.0)
        self.server.announcer = announcer
        stop = threading.Event()
        threading.Thread(target=announcer.run, args=(stop, 0.05), daemon=True).start()
        self.addCleanup(stop.set)
        return announcer

    def until(self, check: Any, seconds: float = 5) -> None:
        deadline = time.monotonic() + seconds
        while not check():
            if time.monotonic() > deadline:
                raise AssertionError(f"Waited {seconds:g} s")
            time.sleep(0.02)

    def test_the_app_is_told_when_qwen_wakes_and_sleeps_without_sending_audio(self) -> None:
        life = Lifecycle(clock=Clock())
        self.server = self.serve(life)
        app = self.app()
        app.wait("state", state="dozing")
        life.wake("the Wake button")
        app.wait("state", state="listening")
        life.sleep("the Mac", full=True)
        app.wait("state", state="asleep")

    def test_an_announcement_is_said_on_the_stream_and_notified_only_when_unanswered(self) -> None:
        announcer = self.announcer(listen=0.5)
        app = self.app()
        self.until(lambda: self.server.app_connected)
        announcer.announce(Announcement("I finished the research.", kind="done"))
        _at, shown = app.wait("event")
        self.assertEqual((shown["say"], shown["spoken"], shown["kind"]), ("I finished the research.", True, "done"))
        _at, said = app.wait("say", text="I finished the research.")
        app.wait("audio")
        self.assertEqual(self.notified, [], "not before it has played and nobody answered")
        played = time.monotonic()
        app.socket.send_json({"type": "played", "id": said["id"]})
        self.until(lambda: self.notified == ["I finished the research."])
        self.assertLess(time.monotonic() - played, 2.5, "reported said, so half a second's wait, not three")
        self.assertTrue(self.server.events.after(0)[0].app, "the event says the app says it on the Mac")
        app.socket.close()
        self.until(lambda: not self.server.app_connected)
        self.assertFalse(self.server.push("Later news.").app)

    def test_the_answer_to_an_announcement_is_heard_even_while_qwen_dozes(self) -> None:
        life = Lifecycle(clock=Clock())
        self.server = self.serve(life)
        announcer = self.announcer(listen=3.0)
        app = self.app()
        app.wait("state", state="dozing")
        announcer.announce(Announcement("Reminder: call the bank.", kind="reminder"))
        _at, said = app.wait("say", text="Reminder: call the bank.")
        app.socket.send_json({"type": "played", "id": said["id"]})
        app.wait("state", state="listening")
        self.hears.said.append("okay")
        app.send(quiet(0.3) + tone(0.6) + quiet(1.2))
        app.wait("heard", final=True, text="okay")
        self.until(lambda: announcer.waiting() == 0)
        self.assertEqual((self.notified, life.state), ([], "awake"), "answered, and the answer woke Qwen")

    def test_talking_over_an_announcement_stops_it_and_is_the_next_turn(self) -> None:
        self.speaker.seconds = 1.0
        announcer = self.announcer(listen=5.0)
        app = self.app()
        app.send(quiet(0.4))
        announcer.announce(Announcement("First update. Second update. Third update.", kind="done"))
        app.wait("audio")
        began = time.monotonic()
        self.hears.said.append("hold on")
        app.send(tone(0.3), paced=True)
        stopped, _ = app.wait("stop", after=began)
        self.assertLess(stopped - began, 0.4, "Q-CONV6, for announcements too")
        app.send(quiet(1.2))
        app.wait("heard", final=True, text="hold on")
        self.until(lambda: announcer.waiting() == 0)
        self.assertEqual(self.notified, [], "talked over is heard: no notification")

    def test_an_announcement_waits_for_a_reply_to_end_and_is_reported_waiting(self) -> None:
        announcer = self.announcer(listen=0.5)
        reports: list[str] = []
        heard = announcer.heard

        def spy(event: int, state: str, seconds: float = 0.0) -> bool:
            reports.append(state)
            return heard(event, state, seconds)

        announcer.heard = spy  # type: ignore[method-assign]
        self.model.rounds = [["One. ", 0.6, "Two."]]
        app = self.app()
        app.socket.send_json({"type": "text", "text": "count for me"})
        app.wait("say", text="One.")
        announcer.announce(Announcement("Rain at 4.", kind="done"))
        app.wait("say", text="Rain at 4.")
        self.assertEqual(app.said()[:3], ["One.", "Two.", "Rain at 4."], "after the reply, never over it")
        self.assertEqual(reports[:1], ["pending"])

    def test_got_it_from_the_app_answers_an_announcement(self) -> None:
        announcer = self.announcer(listen=5.0)
        app = self.app()
        announcer.announce(Announcement("Your report is ready.", kind="done"))
        _at, shown = app.wait("event")
        app.socket.send_json({"type": "ack", "id": shown["id"]})
        self.until(lambda: announcer.waiting() == 0)
        self.assertEqual(self.notified, [])

    def test_an_event_only_to_show_reaches_the_app_unsaid(self) -> None:
        app = self.app()
        self.server.push("Reminder: call Mom.", speak=False, kind="reminder")
        _at, shown = app.wait("event")
        self.assertEqual((shown["say"], shown["spoken"]), ("Reminder: call Mom.", False))
        time.sleep(0.3)
        self.assertNotIn("say", app.kinds(), "quiet hours or Focus: shown, never said")


class ChannelTests(StreamTestCase):
    def test_the_apps_rate_and_format_are_its_to_say(self) -> None:
        self.model.rounds = [["Heard you."]]
        app = self.app(rate=48_000, fmt="f32le", channels=2)
        floats = array("f", [0.25 * math.sin(2 * math.pi * 300 * i / 48_000) for i in range(int(0.6 * 48_000))
                             for _ in (0, 1)]).tobytes()
        self.hears.said.append("hello")
        app.send(array("f", [0.0] * 2 * 14_400).tobytes(), size=7680)
        app.send(floats, size=7680)
        app.send(array("f", [0.0] * 2 * 57_600).tobytes(), size=7680)
        app.wait("say", text="Heard you.")

    def test_without_a_hello_the_app_is_told_what_to_send(self) -> None:
        socket = wsproto.connect(f"ws://127.0.0.1:{self.server.port}/api/stream",
                                 headers={"X-Assistant-Token": self.server.token})
        socket.send_bytes(quiet(0.1))
        message = socket.receive()
        assert message is not None
        self.assertIn("Send {\"type\": \"hello\"", json.loads(message[1])["message"])
        self.assertIsNone(socket.receive(), "and the stream ends")

    def test_the_channel_is_local_and_needs_the_token(self) -> None:
        with self.assertRaisesRegex(wsproto.WebSocketError, "401"):
            wsproto.connect(f"ws://127.0.0.1:{self.server.port}/api/stream")
        upgrade = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
                   "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "X-Assistant-Token": self.server.token}
        for headers, status in (({"Host": TAILNET, "X-Forwarded-For": "100.101.102.103"}, 403),
                                ({"Host": f"127.0.0.1:{self.server.port}", "Upgrade": "h2c"}, 400),
                                ({"Host": f"127.0.0.1:{self.server.port}", "Origin": "https://evil.example"}, 403)):
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
                connection.request("GET", "/api/stream", headers={**upgrade, **headers})
                self.assertEqual(connection.getresponse().status, status)
                connection.close()


class TalkTests(StreamTestCase):
    def test_talking_from_terminal_streams_the_microphone_and_plays_qwens_voice(self) -> None:
        from assistant.core.fsutil import write_json
        from assistant.voice.talk import talk

        self.model.rounds = [["Hi there. ", "How can I help?"]]
        self.hears.said.append("hello")
        state = self.tmp / "voice-state.json"
        write_json(state, {"port": self.server.port, "token": self.server.token})
        stop = threading.Event()
        said = quiet(0.3) + tone(0.6) + quiet(1.2)
        frames = [array("h", said[start:start + FRAME_BYTES]) for start in range(0, len(said), FRAME_BYTES)]

        class Microphone:
            def frames(self, stopping: threading.Event) -> Any:
                yield from frames
                stopping.wait(10)

        played: list[tuple[int, bool, str]] = []

        class Player:
            def add(self, sentence: int, audio: bytes | None, text: str) -> None:
                played.append((sentence, audio is not None, text))
                if len(played) == 2:
                    stop.set()

            def stop(self) -> None:
                played.append((0, False, "stopped"))

            def close(self) -> None:
                return

        lines: list[str] = []
        self.assertEqual(talk(state, lines.append, microphone=Microphone(), player=Player(), stop=stop), 0)
        self.assertEqual(played, [(1, True, "Hi there."), (2, True, "How can I help?")])
        self.assertEqual(lines[1:], ["You: hello", "Qwen: Hi there.", "Qwen: How can I help?"])
        self.assertEqual(talk(self.tmp / "nowhere.json", lines.append), 1)
        self.assertIn("isn't running", lines[-1])

    def test_the_player_plays_in_order_tells_the_core_and_stops_at_once(self) -> None:
        from assistant.voice.talk import Player

        played: list[int] = []
        started: list[str] = []
        release = threading.Event()

        class Process:
            def __init__(self, what: str) -> None:
                started.append(what)
                self.stopped = threading.Event()

            def wait(self) -> None:
                (release if release.is_set() else self.stopped).wait(5)

            def terminate(self) -> None:
                self.stopped.set()

        player = Player(played.append, play=lambda path: Process(Path(path).suffix), speak=lambda text: Process(text))
        player.add(1, b"RIFF", "one")
        player.add(2, None, "two")
        deadline = time.monotonic() + 5
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        player.stop()
        player.add(3, None, "three")
        release.set()
        while len(played) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual((started, played), ([".wav", "three"], [1, 3]), "two was dropped; three said by macOS")
        player.close()
