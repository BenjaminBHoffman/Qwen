"""The speech engines (FR-A2, FR-A3, FR-A7, NFR-4.4): real ffmpeg, and stand-ins for the MLX and ONNX libraries."""

from __future__ import annotations

import io
import math
import struct
import subprocess
import sys
import threading
import types
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

from assistant.voice import speech, tts, wakeword
from assistant.voice.engines import wav_bytes
from assistant.voice.speech import ParakeetTranscriber, SpeechError, WhisperTranscriber, to_wav16k
from assistant.voice.tts import KokoroSpeaker
from assistant.voice.wakeword import WakeWord
from tests.helpers import TempDirTestCase


def opus_recording(seconds: float = 1.0) -> bytes:
    done = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                           f"sine=frequency=440:duration={seconds}:sample_rate=48000", "-c:a", "libopus", "-f", "webm",
                           "pipe:1"], capture_output=True, check=True)
    return done.stdout


def wav_format(data: bytes) -> tuple[int, int, int]:
    with wave.open(io.BytesIO(data)) as reader:
        return reader.getframerate(), reader.getnchannels(), reader.getsampwidth()


class ConversionTests(TempDirTestCase):
    def test_a_browser_recording_becomes_16khz_mono_16bit_wav(self) -> None:
        self.assertEqual(wav_format(to_wav16k(opus_recording())), (16000, 1, 2))
        with self.assertRaises(SpeechError) as caught:
            to_wav16k(b"not audio at all")
        self.assertIn("couldn't read the recording", str(caught.exception))
        with self.assertRaises(SpeechError) as caught:
            to_wav16k(b"x", ffmpeg=str(self.tmp / "missing-ffmpeg"))
        self.assertIn("brew install ffmpeg", str(caught.exception))


class TranscriberTests(TempDirTestCase):
    def fake_parakeet(self, seen: list[str], *, broken: bool = False) -> types.ModuleType:
        module = types.ModuleType("parakeet_mlx")

        class Model:
            def transcribe(self, path: str) -> Any:
                seen.append(path)
                assert wav_format(Path(path).read_bytes()) == (16000, 1, 2)
                return types.SimpleNamespace(text="  turn on   performance tracking ")

        def from_pretrained(name: str) -> Model:
            if broken:
                raise OSError("no such model")
            seen.append(name)
            return Model()

        module.from_pretrained = from_pretrained  # type: ignore[attr-defined]
        return module

    def test_parakeet_loads_in_the_background_and_leaves_no_file_behind(self) -> None:
        seen: list[str] = []
        with mock.patch.dict(sys.modules, {"parakeet_mlx": self.fake_parakeet(seen)}):
            engine = ParakeetTranscriber("mlx-community/parakeet-tdt-0.6b-v3")
            self.assertFalse(engine.available)
            engine.start()
            engine.model(wait=5)
            self.assertTrue(engine.available)
            self.assertEqual(engine.transcribe(opus_recording(), "audio/webm;codecs=opus"),
                             "turn on performance tracking")
        self.assertEqual(seen[0], "mlx-community/parakeet-tdt-0.6b-v3")
        self.assertFalse(Path(seen[1]).exists())

    def test_a_model_that_fails_to_load_says_why_and_typing_still_works(self) -> None:
        with mock.patch.dict(sys.modules, {"parakeet_mlx": self.fake_parakeet([], broken=True)}):
            engine = ParakeetTranscriber("x")
            with self.assertLogs("assistant.voice.speech", level="WARNING"):
                engine.start()
                engine._ready.wait(5)
        self.assertFalse(engine.available)
        with self.assertRaises(SpeechError) as caught:
            engine.transcribe(opus_recording(), "audio/webm")
        self.assertIn("Parakeet couldn't load: no such model", str(caught.exception))

    def test_whisper_is_the_fallback_and_auto_prefers_parakeet(self) -> None:
        module = types.ModuleType("faster_whisper")
        calls: list[tuple[str, Any]] = []

        class WhisperModel:
            def __init__(self, name: str, **options: Any) -> None:
                calls.append(("load", (name, options)))

            def transcribe(self, path: str, **options: Any) -> tuple[Any, Any]:
                calls.append(("transcribe", options))
                return iter([types.SimpleNamespace(text=" Hello"), types.SimpleNamespace(text=" there. ")]), None

        module.WhisperModel = WhisperModel  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"faster_whisper": module}):
            engine = WhisperTranscriber("base.en")
            engine.start()
            engine.model(wait=5)
            self.assertEqual(engine.transcribe(opus_recording(), "audio/webm"), "Hello there.")
        self.assertEqual(calls[0], ("load", ("base.en", {"device": "cpu", "compute_type": "int8"})))
        self.assertEqual(calls[1], ("transcribe", {"language": "en", "vad_filter": True}))
        both = {"parakeet_mlx", "faster_whisper"}
        pick = lambda engine, have: speech.choose(engine, parakeet_model="p", whisper_model="w",  # noqa: E731
                                                  installed=lambda m: m in have)
        self.assertIsInstance(pick("auto", both), ParakeetTranscriber)
        self.assertIsInstance(pick("auto", {"faster_whisper"}), WhisperTranscriber)
        self.assertIsInstance(pick("whisper", both), WhisperTranscriber)
        self.assertIsNone(pick("parakeet", {"faster_whisper"}))
        self.assertIsNone(pick("auto", set()))


class KokoroTests(TempDirTestCase):
    def test_sentences_are_voiced_at_24khz_after_a_warm_up(self) -> None:
        asked: list[dict[str, Any]] = []

        class Model:
            def generate(self, **options: Any) -> Any:
                asked.append(options)
                tone = np.array([math.sin(n / 10) * 0.3 for n in range(2400)], dtype=np.float32)
                yield types.SimpleNamespace(audio=tone)
                yield types.SimpleNamespace(audio=tone)

        speaker = KokoroSpeaker("mlx-community/Kokoro-82M-bf16", voice="bf_emma", speed=1.2,
                                loader=lambda name: Model())
        self.assertIsNone(speaker.wav("Too early."))
        speaker.start()
        speaker.model(wait=5)
        audio = speaker.wav("Your brief is ready.")
        assert audio is not None
        self.assertEqual(wav_format(audio), (24000, 1, 2))
        with wave.open(io.BytesIO(audio)) as reader:
            self.assertEqual(reader.getnframes(), 4800)
        self.assertEqual(asked[0]["text"], "Ready.")
        self.assertEqual({k: asked[1][k] for k in ("voice", "speed", "lang_code")},
                         {"voice": "bf_emma", "speed": 1.2, "lang_code": "b"})
        self.assertIsNone(tts.choose("system", model_name="m", voice="af_heart", speed=1, installed=lambda m: True))
        chosen = tts.choose("auto", model_name="m", voice="af_heart", speed=1, installed=lambda m: m == "mlx_audio")
        assert isinstance(chosen, tts.PersonaSpeaker)
        self.assertIsInstance(chosen.builtin, KokoroSpeaker, "Kokoro speaks, inside the persona's speaker")
        self.assertIsNone(chosen.cloner, "no cloning model, no cloning")
        cloning = tts.choose("auto", model_name="m", voice="af_heart", speed=1, cloning_model="clone/model",
                             installed=lambda m: m == "mlx_audio")
        assert cloning is not None
        self.assertIsInstance(cloning.cloner, tts.CloningSpeaker)


class CloningTests(TempDirTestCase):
    """A persona's own voice (Q-CONV4): the clone once it has loaded, Kokoro until then, at the next sentence."""

    def test_a_persona_with_a_recording_speaks_in_its_cloned_voice_and_kokoro_stands_in(self) -> None:
        kokoro_asked: list[dict[str, Any]] = []
        clone_asked: list[dict[str, Any]] = []

        class Kokoro:
            def generate(self, **options: Any) -> Any:
                kokoro_asked.append(options)
                yield types.SimpleNamespace(audio=np.zeros(2400, dtype=np.float32))

        class Clone:
            def generate(self, **options: Any) -> Any:
                clone_asked.append(options)
                yield types.SimpleNamespace(audio=np.zeros(4410, dtype=np.float32), sample_rate=44_100)

        loaded = threading.Event()

        def load_clone(name: str) -> Clone:
            loaded.wait(10)
            return Clone()

        builtin = KokoroSpeaker("kokoro", voice="af_heart", loader=lambda name: Kokoro())
        speaker = tts.PersonaSpeaker(builtin, tts.CloningSpeaker("clone/model", loader=load_clone))
        speaker.start()
        builtin.model(wait=5)
        recording = self.tmp / "jarvis-voice.wav"
        speaker.use(voice="bm_george", recording=recording, transcript="Good evening, sir.")
        self.assertTrue(speaker.cloning)
        first = speaker.wav("One moment.")
        self.assertEqual((wav_format(first), kokoro_asked[-1]["voice"]), ((24_000, 1, 2), "bm_george"),
                         "the clone is still loading: the built-in voice says it, never silence")
        loaded.set()
        assert speaker.cloner is not None
        speaker.cloner.model(wait=5)
        cloned = speaker.wav("Good evening.")
        self.assertEqual(wav_format(cloned), (44_100, 1, 2), "the clone's own rate")
        self.assertEqual(clone_asked[-1], {"text": "Good evening.", "ref_audio": str(recording),
                                           "ref_text": "Good evening, sir."})
        speaker.use(voice="af_heart")
        speaker.wav("Back to normal.")
        self.assertEqual((len(clone_asked), kokoro_asked[-1]["voice"]), (1, "af_heart"), "no recording, no clone")
        sample = speaker.preview("Hello.", voice="bf_emma")
        self.assertEqual((wav_format(sample), kokoro_asked[-1]["voice"], speaker.voice), ((24_000, 1, 2), "bf_emma",
                                                                                          "af_heart"),
                         "a preview doesn't switch the voice")
        speaker.unload()
        self.assertFalse(builtin.available or speaker.cloner.available, "both let go while Qwen sleeps")

    def test_without_a_cloning_model_a_recording_changes_nothing(self) -> None:
        builtin = KokoroSpeaker("kokoro", voice="af_heart", loader=lambda name: types.SimpleNamespace(
            generate=lambda **options: iter([types.SimpleNamespace(audio=np.zeros(240, dtype=np.float32))])))
        speaker = tts.PersonaSpeaker(builtin)
        speaker.use(voice="bm_george", recording=self.tmp / "voice.wav")
        self.assertFalse(speaker.cloning)
        speaker.start()
        builtin.model(wait=5)
        self.assertEqual(wav_format(speaker.wav("Hi.")), (24_000, 1, 2))


class WakeWordTests(TempDirTestCase):
    def test_each_session_has_its_own_state_and_a_wake_resets_it(self) -> None:
        made: list[Any] = []

        class Detector:
            def __init__(self) -> None:
                self.frames = 0
                made.append(self)

            def predict(self, frame: Any) -> dict[str, float]:
                self.frames += 1
                assert len(frame) == 1280
                return {"hey_jarvis_v0.1": min(1.0, float(np.sqrt(np.mean(frame.astype(np.float64) ** 2))) / 8000)}

        wake = WakeWord("hey jarvis", threshold=0.5, factory=Detector)
        wake.start()
        wake.model(wait=5)
        quiet = struct.pack("<8000h", *([100] * 8000))
        loud = struct.pack("<8000h", *([6000, -6000] * 4000))
        self.assertEqual(wake.feed("window-a", quiet)[1], False)
        self.assertEqual(wake.feed("window-b", quiet)[1], False)
        score, woke = wake.feed("window-a", loud)
        self.assertTrue(woke)
        self.assertGreaterEqual(score, 0.5)
        self.assertEqual(made[1].frames, 12, "two half-second pieces make twelve whole 80 ms frames")
        wake.feed("window-a", quiet)
        self.assertEqual(len(made), 4, "the session's state was reset after it woke")

    def test_a_failing_detector_scores_zero(self) -> None:
        class Broken:
            def predict(self, frame: Any) -> dict[str, float]:
                raise RuntimeError("onnx")

        wake = WakeWord("hey_jarvis", factory=Broken)
        wake.start()
        wake.model(wait=5)
        with self.assertLogs("assistant.voice.wakeword", level="ERROR"):
            self.assertEqual(wake.feed("s", struct.pack("<2560h", *([0] * 2560))), (0.0, False))
        self.assertIsNone(wakeword.choose(None, threshold=0.5, installed=lambda m: True))
        self.assertIsNone(wakeword.choose("hey_jarvis", threshold=0.5, installed=lambda m: False))


class ThreadAffinityTests(TempDirTestCase):
    """MLX models work only on the thread that made them; requests arrive on other threads (found on the Mac)."""

    @staticmethod
    def mlx_like() -> Any:
        home = threading.get_ident()

        def check() -> None:
            if threading.get_ident() != home:
                raise RuntimeError("There is no Stream(gpu, 0) in current thread.")

        return check

    def test_transcription_runs_on_the_thread_that_loaded_the_model(self) -> None:
        module = types.ModuleType("parakeet_mlx")
        outer = self

        class Model:
            def __init__(self) -> None:
                self.check = outer.mlx_like()

            def transcribe(self, path: str) -> Any:
                self.check()
                return types.SimpleNamespace(text="turn on tracking")

        module.from_pretrained = lambda name: Model()  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"parakeet_mlx": module}):
            engine = ParakeetTranscriber("mlx-community/parakeet-tdt-0.6b-v3")
            engine.start()
            engine.model(wait=5)
            with ThreadPoolExecutor(max_workers=2) as requests:
                heard = [requests.submit(engine.transcribe, wav_bytes([0.0] * 1600, rate=16000), "audio/wav")
                         for _ in range(3)]
                self.assertEqual([f.result(10) for f in heard], ["turn on tracking"] * 3)
        assert engine._worker.thread is not None
        self.assertTrue(engine._worker.thread.daemon)

    def test_kokoro_voices_every_sentence_on_its_own_thread(self) -> None:
        outer = self

        class Model:
            def __init__(self) -> None:
                self.check = outer.mlx_like()

            def generate(self, **options: Any) -> Any:
                self.check()
                yield types.SimpleNamespace(audio=np.zeros(2400, dtype=np.float32))

        speaker = KokoroSpeaker("mlx-community/Kokoro-82M-bf16", loader=lambda name: Model())
        speaker.start()
        speaker.model(wait=5)
        with ThreadPoolExecutor(max_workers=1) as requests:
            audio = requests.submit(speaker.wav, "Your brief is ready.").result(10)
        self.assertIsNotNone(audio)
        self.assertEqual(wav_format(audio or b""), (24000, 1, 2))
