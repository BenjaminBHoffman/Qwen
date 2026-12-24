"""The wake word (Q-WAKE1 to Q-WAKE3): clips from a stand-in ``say``, training on stand-in features, measuring false
wakes and recommending a threshold, finding the trained model, the listener, and the voice server's part."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import threading
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

import numpy as np

from assistant.cli import main
from assistant.core.artifacts import Artifacts
from assistant.core.lifecycle import AWAKE, Lifecycle, RemoteLifecycle
from assistant.core.remote import Devices
from assistant.core.settings import Home
from assistant.core.yamledit import set_scalar
from assistant.voice import wakedata, wakeeval, waketrain, wakeword
from assistant.voice.listener import Listener
from assistant.voice.server import LISTENING, VoiceServer, VoiceSettings, wav_seconds
from tests.helpers import TempDirTestCase, write_fake_cli
from tests.test_lifecycle import Clock
from tests.voice_fakes import FakeConversation, FakeSpeaker

FAKE_SAY = r'''
import math, struct, sys, wave
args = sys.argv[1:]
if args[:2] == ["-v", "?"]:
    print("Samantha            en_US    # Hello! My name is Samantha.")
    print("Eddy (English (US)) en_US    # Hello! My name is Eddy.")
    print("Thomas              fr_FR    # Bonjour, je m'appelle Thomas.")
    print("Daniel              en_GB    # Hello! My name is Daniel.")
    sys.exit(0)
assert "--file-format=WAVE" in args and "--data-format=LEI16@16000" in args
out, text = args[args.index("-o") + 1], args[-1]
tone = 300 + (sum(map(ord, text)) % 40) * 20
with wave.open(out, "wb") as clip:
    clip.setnchannels(1); clip.setsampwidth(2); clip.setframerate(16000)
    clip.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * tone * i / 16000)))
                              for i in range(4000)))
'''
RATE = 16_000


def tones(*parts: tuple[float, float], rng: np.random.Generator) -> np.ndarray:
    """A clip of tones ((hertz, seconds), ...), each nudged a little, standing in for spoken syllables."""
    pieces = []
    for hertz, seconds in parts:
        length = int(seconds * RATE * rng.uniform(0.9, 1.1))
        moment = np.arange(length) / RATE
        pieces.append(6000 * np.sin(2 * np.pi * hertz * rng.uniform(0.97, 1.03) * moment))
    return np.concatenate(pieces).astype(np.int16)


class FakeFeatures:
    """Stands in for openWakeWord's AudioFeatures: one 96-number frame per 80 ms step, from the step's spectrum."""

    def __init__(self) -> None:
        self.frames: list[np.ndarray] = []

    def reset(self) -> None:
        self.frames = []

    def __call__(self, samples: np.ndarray) -> int:
        spectrum = np.abs(np.fft.rfft(samples.astype(np.float64)))[: 96 * 6]
        self.frames.append(np.log1p(spectrum.reshape(96, 6).mean(axis=1)))
        return len(samples)

    def get_features(self, count: int) -> np.ndarray:
        recent = self.frames[-count:]
        return np.asarray([np.zeros(96)] * (count - len(recent)) + recent, dtype=np.float32)[None]


class NetDetector:
    """The trained network behind the same streaming interface as openWakeWord's Model (``predict``, ``reset``)."""

    def __init__(self, network: waketrain.Network) -> None:
        self.network, self.features, self.steps = network, FakeFeatures(), 0

    def reset(self) -> None:
        self.features.reset()
        self.steps = 0

    def predict(self, frame: np.ndarray) -> dict[str, float]:
        self.features(frame)
        self.steps += 1
        if self.steps < waketrain.WARMUP:
            return {"qwen_wake_up": 0.0}
        return {"qwen_wake_up": float(self.network.scores(self.features.get_features(waketrain.WINDOW))[0])}


def phrase_set(seed: int, count: int) -> tuple[list[np.ndarray], list[np.ndarray]]:
    """The 'phrase' is a low then a high tone; the near misses are either alone, the two reversed, or another."""
    rng = np.random.default_rng(seed)
    positives = [tones((600, 0.45), (1200, 0.45), rng=rng) for _ in range(count)]
    negatives = []
    for _ in range(count):
        negatives += [tones((600, 0.5), rng=rng), tones((1200, 0.5), rng=rng),
                      tones((1200, 0.45), (600, 0.45), rng=rng), tones((900, 0.9), rng=rng)]
    return positives, negatives


class TrainingTests(unittest.TestCase):
    def test_it_learns_the_phrase_in_order_and_not_its_parts(self) -> None:
        positives, negatives = phrase_set(seed=1, count=16)
        room = np.random.default_rng(2).normal(0, 60, RATE * 20).astype(np.int16)
        x, y = waketrain.collect([(clip, True) for clip in positives] + [(clip, False) for clip in negatives], [room],
                                 FakeFeatures())
        self.assertGreater(int((y == 1).sum()), 100)
        network = waketrain.train(x, y, epochs=30)
        test_positives, test_negatives = phrase_set(seed=7, count=8)
        report = wakeeval.evaluate(NetDetector(network), [(f"p{i}", clip) for i, clip in enumerate(test_positives)],
                                   [(f"n{i}", clip) for i, clip in enumerate(test_negatives)],
                                   [("room", np.random.default_rng(3).normal(0, 60, RATE * 60).astype(np.int16))])
        self.assertIsNotNone(report.recommended, wakeeval.describe(report, 0.5))
        assert report.recommended is not None
        self.assertGreaterEqual(report.detected[report.recommended], 0.85, wakeeval.describe(report, 0.5))
        self.assertEqual(report.false_wakes[report.recommended], 0)

    def test_training_needs_both_kinds_and_is_repeatable(self) -> None:
        x = np.random.default_rng(0).normal(size=(40, 16, 96)).astype(np.float32)
        with self.assertRaisesRegex(ValueError, "both with and without"):
            waketrain.train(x, np.zeros(40, dtype=np.int8))
        y = (np.arange(40) % 4 == 0).astype(np.int8)
        first, second = waketrain.train(x, y, epochs=3), waketrain.train(x, y, epochs=3)
        self.assertTrue(np.array_equal(first.scores(x), second.scores(x)), "the same examples give the same model")

    @unittest.skipUnless(importlib.util.find_spec("onnx") and importlib.util.find_spec("onnxruntime"),
                         "needs the wakeword extra (onnx, onnxruntime)")
    def test_the_exported_model_matches_and_has_openwakewords_shapes(self) -> None:
        import tempfile
        from pathlib import Path

        x = np.random.default_rng(0).normal(size=(60, 16, 96)).astype(np.float32)
        network = waketrain.train(x, (np.arange(60) % 3 == 0).astype(np.int8), epochs=3)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "qwen_wake_up.onnx"
            waketrain.export(network, path, "qwen_wake_up")
            self.assertLess(waketrain.verify(path, network, x), 1e-4)


class EvaluationTests(unittest.TestCase):
    def test_wakes_count_once_per_two_seconds(self) -> None:
        scores = np.zeros(100)
        scores[[10, 12, 30, 60]] = 0.9
        self.assertEqual(wakeeval.wakes(scores, 0.5), 2)

    def test_it_recommends_the_lowest_threshold_that_wakes_for_nothing_else(self) -> None:
        hour_of_room = np.full(45_000, 0.08)
        report = wakeeval.summarize([0.8, 0.9], [("queen wake up", 0.4), ("when", 0.1)], [hour_of_room], 1.0)
        self.assertEqual((report.recommended, report.detected[0.45], report.false_wakes[0.4]), (0.45, 1.0, 1))
        self.assertEqual((report.per_hour[0.05], report.per_hour[0.1]), (1731.0, 0.0), "once per two seconds")
        text = wakeeval.describe(report, 0.5)
        self.assertIn("Recommended threshold: 0.45 (now 0.50); it hears 100% of the phrase clips.", text)
        self.assertIn("Closest false wakes: queen wake up (0.40), when (0.10)", text)
        upside_down = wakeeval.summarize([0.4], [("queen", 0.9)], [], 0.0)
        self.assertIsNone(upside_down.recommended)
        self.assertIn("record more of your voice", wakeeval.describe(upside_down, 0.5))


class ClipTests(TempDirTestCase):
    def test_macos_voices_say_every_clip_once(self) -> None:
        say = str(write_fake_cli(self.tmp, "say", FAKE_SAY))
        self.assertEqual(wakedata.voices(say), ["Samantha", "Eddy (English (US))", "Daniel"])
        self.assertEqual(wakedata.generate(self.tmp, say=say, chosen=["Samantha"]), (49, 0))
        self.assertEqual(wakedata.generate(self.tmp, say=say, chosen=["Samantha"]), (0, 49), "only what's missing")
        positives = wakedata.clips(self.tmp, "generated", "positive")
        self.assertEqual(len(positives), 9, "three ways of saying it, at three rates")
        self.assertEqual(len(wakedata.read(positives[0])), 4000)
        self.assertEqual(len({wakedata.held_out(path) for path in positives}), 1, "held out by voice, whole")

    def test_placing_a_phrase_keeps_16_bit_range_and_says_where_it_ends(self) -> None:
        rng = np.random.default_rng(0)
        loud = np.full(RATE, 30000, dtype=np.int16)
        mixed, end = wakedata.place(loud, np.full(RATE, 20000, dtype=np.int16), rng)
        self.assertEqual((len(mixed), end), (int(1.5 * RATE) + RATE + int(0.4 * RATE), int(1.5 * RATE) + RATE))
        self.assertLessEqual(int(np.abs(mixed.astype(np.int64)).max()), 32768)
        quiet, _end = wakedata.place(loud, np.zeros(0, dtype=np.int16), rng)
        self.assertGreater(float(np.abs(quiet[:RATE].astype(np.float64)).mean()), 0, "no background: quiet noise")


class ModelTests(TempDirTestCase):
    def test_a_model_trained_here_is_found_before_a_pre_trained_name(self) -> None:
        home = Home(self.tmp / "home")
        self.assertIsNone(wakeword.model_target("qwen_wake_up", home), "it has to be trained first")
        self.assertEqual(wakeword.model_target("hey jarvis", home), "hey_jarvis")
        self.assertIsNone(wakeword.choose("qwen_wake_up", threshold=0.5, installed=lambda _name: True, home=home))
        path = home.data / "wakewords" / "qwen_wake_up.onnx"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"onnx")
        self.assertEqual(wakeword.model_target("qwen_wake_up", home), str(path))
        chosen = wakeword.choose("qwen_wake_up", threshold=0.5, installed=lambda _name: True, home=home)
        self.assertEqual(getattr(chosen, "target", None), str(path))


class FakeRemote:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.talking = False
        self.answer: dict[str, Any] | None = {"state": AWAKE}

    def speaking(self) -> bool:
        return self.talking

    def act(self, action: str, **extra: Any) -> dict[str, Any] | None:
        self.calls.append((action, extra))
        return self.answer


class Scripted:
    def __init__(self, scores: list[float]) -> None:
        self.scores, self.resets = list(scores), 0

    def predict(self, frame: np.ndarray) -> dict[str, float]:
        return {"qwen_wake_up": self.scores.pop(0) if self.scores else 0.0}

    def reset(self) -> None:
        self.resets += 1


class ListenerTests(unittest.TestCase):
    def listen(self, scores: list[float], remote: FakeRemote, step: float = 0.08) -> tuple[int, Scripted, list[str]]:
        clock, detector, said = Clock(), Scripted(scores), []

        def frames(_stop: threading.Event) -> Iterator[np.ndarray]:
            for _ in scores:
                yield np.zeros(1280, dtype=np.int16)
                clock.advance(step)

        listener = Listener(detector, 0.5, frames=frames, remote=remote, clock=clock, say=said.append)
        woke = listener.run(threading.Event())
        return woke, detector, said

    def test_the_phrase_wakes_qwen_once_and_the_window_listens(self) -> None:
        remote = FakeRemote()
        woke, detector, said = self.listen([0.1, 0.9, 0.95, 0.2], remote)
        self.assertEqual((woke, remote.calls, detector.resets), (1, [("wake", {"listen": True})], 1))
        self.assertIn("Qwen is awake", said[0])

    def test_started_by_the_app_it_stops_once_the_app_is_gone(self) -> None:
        clock, detector, said, remote = Clock(), Scripted([0.1] * 60), [], FakeRemote()
        answers, fed = iter([True, False]), []

        def frames(stop: threading.Event) -> Iterator[np.ndarray]:
            for _ in range(60):
                if stop.is_set():
                    return
                fed.append(1)
                yield np.zeros(1280, dtype=np.int16)

        listener = Listener(detector, 0.5, frames=frames, remote=remote, clock=clock, say=said.append,
                            alive=lambda: next(answers))
        self.assertEqual(listener.run(threading.Event()), 0)
        self.assertEqual(len(fed), 13, "checked about once a second: every twelve frames of 80 ms")
        self.assertIn("has quit", said[-1])

    def test_after_two_seconds_it_can_wake_again(self) -> None:
        remote = FakeRemote()
        self.assertEqual(self.listen([0.9, 0.9, 0.9], remote, step=1.0)[0], 2)

    def test_while_qwen_speaks_the_phrase_is_ignored(self) -> None:
        remote = FakeRemote()
        remote.talking = True
        woke, detector, _said = self.listen([0.9], remote)
        self.assertEqual((woke, remote.calls, detector.resets), (0, [], 1), "Qwen can't wake itself")

    def test_without_a_voice_server_it_says_so(self) -> None:
        remote = FakeRemote()
        remote.answer = None
        woke, _detector, said = self.listen([0.9], remote)
        self.assertEqual(woke, 0)
        self.assertIn("isn't running", said[0])


class ServerTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = Clock()
        self.life = Lifecycle(clock=Clock())
        self.server = VoiceServer(FakeConversation(), settings=VoiceSettings(port=0),
                                  devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"),
                                  artifacts=Artifacts(self.tmp / "artifacts"), state_path=self.tmp / "voice.json",
                                  speaker=FakeSpeaker(seconds=0.5), lifecycle=self.life, clock=self.clock)
        self.server.start()
        self.addCleanup(self.server.stop)

    def post(self, path: str, body: dict[str, Any]) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        connection.request("POST", path, body=json.dumps(body).encode(), headers={
            "Host": f"127.0.0.1:{self.server.port}", "X-Assistant-Token": self.server.token,
            "Origin": f"http://127.0.0.1:{self.server.port}", "Content-Type": "application/json"})
        status = connection.getresponse().status
        connection.close()
        return status

    def test_qwen_is_speaking_while_its_sentences_play(self) -> None:
        remote = RemoteLifecycle(self.tmp / "voice.json")
        self.assertEqual(wav_seconds(FakeSpeaker(seconds=0.5).wav("Hi.")), 0.5)
        self.assertFalse(remote.speaking())
        self.assertEqual(self.post("/api/tts", {"text": "One."}), 200)
        self.assertEqual(self.post("/api/tts", {"text": "Two."}), 200)
        self.assertTrue(remote.speaking())
        self.clock.advance(0.99)
        self.assertTrue(self.server.speaking, "the second sentence plays after the first")
        self.clock.advance(0.02)
        self.assertFalse(remote.speaking())

    def test_the_wake_phrase_makes_only_the_window_on_the_mac_listen(self) -> None:
        self.assertEqual(self.post("/api/lifecycle", {"action": "wake", "listen": True}), 200)
        self.assertEqual(self.life.state, AWAKE)
        events = self.server.events.after(0)
        self.assertEqual([(event.say, event.follow_up, event.where) for event in events], [(LISTENING, True, "mac")])
        self.assertEqual(self.post("/api/lifecycle", {"action": "wake"}), 200)
        self.assertEqual(len(self.server.events.after(0)), 1, "a plain wake asks nothing of the window")


class CommandTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        main(["--home", str(self.home.root), "init"], out=lambda _line: None)

    def run_cli(self, *args: str) -> tuple[int, str]:
        lines: list[str] = []
        code = main(["--home", str(self.home.root), "wakeword", *args], out=lines.append)
        return code, "\n".join(lines)

    def test_clips_come_from_say_and_each_command_says_what_it_needs(self) -> None:
        folder = self.tmp / "bin"
        folder.mkdir()
        write_fake_cli(folder, "say", FAKE_SAY)
        with mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"}):
            code, text = self.run_cli("clips", "--voices", "1")
        self.assertEqual(code, 0, text)
        self.assertIn("Wrote 49 clips (0 were already there)", text)
        real = importlib.util.find_spec
        absent = {"openwakeword", "onnx", "onnxruntime", "sounddevice"}
        with mock.patch("importlib.util.find_spec", lambda name, *rest: None if name in absent else real(name, *rest)):
            self.assertEqual(self.run_cli("test"), (1, "There's no \"Qwen wake up\" model yet: run `assistant "
                                                       "wakeword clips`, then `assistant wakeword train`."))
            code, text = self.run_cli("train")
            self.assertEqual(code, 1)
            self.assertIn("Training needs openwakeword, onnx, onnxruntime", text)
            self.assertIn("record", self.run_cli("record", "positive")[1].lower())
            path = self.home.data / "wakewords" / "qwen_wake_up.onnx"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"onnx")
            set_scalar(self.home.assistant_yaml, ["voice", "wake_word"], "qwen_wake_up")
            self.assertIn("Listening needs openwakeword, sounddevice", self.run_cli("listen")[1])

    def test_the_doctor_says_when_the_model_isnt_trained(self) -> None:
        set_scalar(self.home.assistant_yaml, ["voice", "wake_word"], "qwen_wake_up")
        real = importlib.util.find_spec
        lines: list[str] = []
        with mock.patch("importlib.util.find_spec",
                        lambda name, *rest: object() if name == "openwakeword" else real(name, *rest)):
            main(["--home", str(self.home.root), "doctor"], out=lines.append)
        self.assertIn("✗ wake word: the model for \"qwen_wake_up\" isn't trained yet", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
