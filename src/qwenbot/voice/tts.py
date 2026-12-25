"""Spoken replies in a natural voice (FR-A3): Kokoro (MLX), one sentence at a time.

Verified against mlx-audio's documentation: ``load_model("mlx-community/Kokoro-82M-bf16")``, then
``model.generate(text=…, voice=…, speed=…, lang_code=…)`` yields results whose ``audio`` is the waveform, at
24 kHz.

Guarantees: the model loads in the background when the server starts and warms up by saying "Ready." (NFR-4.4),
on the engine's own worker thread, where every sentence is voiced too (MLX models only work on the thread that made
them);
until then ``available`` is false and the window uses the Mac's own voices. A sentence that fails to voice returns
nothing, so the window falls back for it.
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .engines import wav_bytes
from .speech import _Background

log = logging.getLogger(__name__)
RATE = 24_000


class KokoroSpeaker(_Background):
    name = "Kokoro"

    def __init__(self, model_name: str, *, voice: str = "af_heart", speed: float = 1.0,
                 loader: Callable[[str], Any] | None = None) -> None:
        def load() -> Any:
            if loader is not None:
                return loader(model_name)
            from mlx_audio.tts.utils import load_model  # type: ignore[import-not-found]

            return load_model(model_name)

        super().__init__(load)
        self.voice = voice
        self.speed = speed

    def warm_up(self) -> None:
        self._voice(self._model, "Ready.")

    def wav(self, text: str) -> bytes | None:
        if not self.available:
            self.start()
            return None
        try:
            return bytes(self.call(self._voice, self._model, text, timeout=60))
        except Exception:
            log.exception("Kokoro couldn't voice a sentence")
            return None

    def _voice(self, model: Any, text: str) -> bytes:
        samples: list[float] = []
        for result in model.generate(text=text, voice=self.voice, speed=self.speed, lang_code=self.voice[:1] or "a"):
            audio = result.audio
            samples.extend(float(value) for value in (audio.tolist() if hasattr(audio, "tolist") else audio))
        if not samples:
            raise RuntimeError("Kokoro returned no audio")
        return wav_bytes(samples, rate=RATE)


class CloningSpeaker(_Background):
    """A persona's own voice, cloned from its recording (Q-CONV4, Q-RISK7), with one of mlx-audio's voice-cloning
    models. Verified December 23, 2026: they share one interface, ``model.generate(text=..., ref_audio=path,
    ref_text=transcript)``, yielding results with ``audio`` and ``sample_rate``; a transcript that matches the
    recording makes the clone steadier. Each sentence is made whole, as Kokoro's are, at the model's own rate."""

    name = "voice cloning"

    def __init__(self, model_name: str, *, loader: Callable[[str], Any] | None = None) -> None:
        def load() -> Any:
            if loader is not None:
                return loader(model_name)
            from mlx_audio.tts.utils import load_model  # type: ignore[import-not-found]

            return load_model(model_name)

        super().__init__(load)
        self.model_name = model_name

    def wav(self, text: str, recording: Path, transcript: str = "") -> bytes | None:
        if not self.available:
            self.start()
            return None
        try:
            return bytes(self.call(self._voice, self._model, text, recording, transcript, timeout=60))
        except Exception:
            log.exception("The cloned voice couldn't voice a sentence; the built-in voice says it")
            return None

    def _voice(self, model: Any, text: str, recording: Path, transcript: str) -> bytes:
        samples: list[float] = []
        rate = RATE
        options: dict[str, Any] = {"text": text, "ref_audio": str(recording)}
        if transcript:
            options["ref_text"] = transcript
        for result in model.generate(**options):
            audio = result.audio
            rate = int(getattr(result, "sample_rate", 0) or rate)
            samples.extend(float(value) for value in (audio.tolist() if hasattr(audio, "tolist") else audio))
        if not samples:
            raise RuntimeError("the voice-cloning model returned no audio")
        return wav_bytes(samples, rate=rate)


class PersonaSpeaker:
    """What the voice server speaks with (Q-CONV4, Q-PERS1): the active persona's cloned voice when it has a recording
    and cloning is set up and loaded, else its built-in Kokoro voice. ``use`` switches persona, which applies at the
    next sentence; a sentence the clone can't make yet (it loads in the background) is said in the built-in voice,
    so switching never leaves Qwen silent. The lifecycle starts, waits for, and unloads both, as one engine."""

    name = "Kokoro"

    def __init__(self, builtin: KokoroSpeaker, cloner: CloningSpeaker | None = None) -> None:
        self.builtin, self.cloner = builtin, cloner
        self.recording: Path | None = None
        self._voice_lock = threading.Lock()  # a preview borrows the voice; nothing else may speak meanwhile
        self.transcript = ""

    @property
    def voice(self) -> str:
        return self.builtin.voice

    @voice.setter
    def voice(self, value: str) -> None:
        self.builtin.voice = value

    @property
    def cloning(self) -> bool:
        """Whether sentences are made in the cloned voice now (or will be once it has loaded)."""
        return self.cloner is not None and self.recording is not None

    def use(self, *, voice: str, recording: Path | None = None, transcript: str = "", speed: float = 1.0) -> None:
        self.builtin.voice = voice
        if hasattr(self.builtin, "speed"):
            self.builtin.speed = speed
        self.recording, self.transcript = (recording, transcript) if self.cloner is not None else (None, "")
        if self.cloning and self.builtin.available:
            self.cloner.start()  # type: ignore[union-attr]

    def wav(self, text: str) -> bytes | None:
        if self.cloning:
            audio = self.cloner.wav(text, self.recording, self.transcript)  # type: ignore[union-attr,arg-type]
            if audio is not None:
                return audio
        with self._voice_lock:
            return self.builtin.wav(text)

    def preview(self, text: str, *, voice: str, recording: Path | None = None, transcript: str = "",
                timeout: float = 90, speed: float | None = None) -> bytes | None:
        """A sample in a voice, without switching to it: the clone when there's a recording and cloning is set up
        (waiting for it to load), else the built-in voice, at ``speed`` when given (the persona's pace)."""
        if recording is not None and self.cloner is not None and self.cloner.wait_ready(timeout):
            audio = self.cloner.wav(text, recording, transcript)
            if audio is not None:
                return audio
        if not self.builtin.wait_ready(timeout):
            return None
        with self._voice_lock:  # so a sentence said meanwhile isn't said in the voice being previewed
            kept, kept_speed = self.builtin.voice, getattr(self.builtin, "speed", None)
            try:
                self.builtin.voice = voice
                if speed is not None and kept_speed is not None:
                    self.builtin.speed = speed
                return self.builtin.wav(text)
            finally:
                self.builtin.voice = kept
                if kept_speed is not None:
                    self.builtin.speed = kept_speed

    # The lifecycle's engine protocol (core/lifecycle.py's EngineResource), for both voices at once.
    @property
    def available(self) -> bool:
        return self.builtin.available

    @property
    def loading(self) -> bool:
        return self.builtin.loading or (self.cloning and self.cloner.loading)  # type: ignore[union-attr]

    @property
    def problem(self) -> str:
        if self.cloning and self.cloner.problem:  # type: ignore[union-attr]
            return f"{self.builtin.problem} The cloned voice: {self.cloner.problem}".strip()  # type: ignore[union-attr]
        return self.builtin.problem

    def start(self) -> None:
        self.builtin.start()
        if self.cloning:
            self.cloner.start()  # type: ignore[union-attr]

    def wait_ready(self, timeout: float) -> bool:
        return self.builtin.wait_ready(timeout)

    def unload(self, timeout: float = 30) -> None:
        self.builtin.unload(timeout)
        if self.cloner is not None:
            self.cloner.unload(timeout)


class VoiceDesigner:
    """A new voice from a description, with Qwen3-TTS VoiceDesign through mlx-audio (decision 25): the description
    goes in ``instruct`` (verified: mlx-audio's Qwen3-TTS takes ``text``, ``instruct`` and ``language``), and the
    result becomes the persona's voice clip, which the cloning voice then keeps consistent from sentence to sentence.

    It loads only while designing (about 2.3 GB at 8-bit) and is let go afterwards, so it never competes with the
    language models for long."""

    def __init__(self, model_name: str, *, loader: Callable[[str], Any] | None = None) -> None:
        self.model_name = model_name
        self._loader = loader

    def design(self, description: str, text: str, *, language: str = "English") -> bytes:
        if self._loader is not None:
            model = self._loader(self.model_name)
        else:
            from mlx_audio.tts.utils import load_model  # type: ignore[import-not-found]

            model = load_model(self.model_name)
        try:
            samples: list[float] = []
            rate = RATE
            for result in model.generate(text=text, instruct=description, language=language):
                audio = result.audio
                rate = int(getattr(result, "sample_rate", 0) or rate)
                samples.extend(float(value) for value in (audio.tolist() if hasattr(audio, "tolist") else audio))
            if not samples:
                raise RuntimeError("the voice designer returned no audio")
            return wav_bytes(samples, rate=rate)
        finally:
            del model
            from .speech import release_memory

            release_memory()


def choose(tts: str, *, model_name: str, voice: str, speed: float, cloning_model: str = "",
           installed: Callable[[str], bool] | None = None) -> PersonaSpeaker | None:
    have = installed or (lambda module: importlib.util.find_spec(module) is not None)
    if tts in ("auto", "kokoro") and have("mlx_audio"):
        cloner = CloningSpeaker(cloning_model) if cloning_model.strip() else None
        return PersonaSpeaker(KokoroSpeaker(model_name, voice=voice, speed=speed), cloner)
    return None
