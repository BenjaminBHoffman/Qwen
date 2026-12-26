"""Speech recognition on the Mac (FR-A2): Parakeet (MLX), else Whisper (faster-whisper), with ffmpeg.

Verified against the libraries' documentation: parakeet-mlx's ``from_pretrained(model).transcribe(path).text``, and
faster-whisper's ``WhisperModel(name).transcribe(path)``, which yields segments with ``text``.

Guarantees:
- The browser's recording (WebM/Opus, MP4/AAC, or WAV) is converted by ffmpeg to 16 kHz mono 16-bit WAV in memory,
  then written to a private temporary file only for the engine to read, and removed at once.
- Models load in the background when the server starts (NFR-4.4), and again on the first use after the lifecycle
  unloaded them; until then ``available`` is false and the window offers typing. A model that fails to load
  says why in the log, and typing keeps working.
- Every call into a model runs on that engine's own worker thread, the one it was loaded on. MLX ties its GPU streams
  to the thread that created them and fails with "There is no Stream(gpu, 0) in current thread" when a model is used
  from another, as every HTTP request thread would (found on the owner's Mac). The worker is a daemon thread, so a
  model still downloading never holds up shutdown.
- ``listen`` starts one turn's recognition for the audio stream (Q6b, Q-RISK10): with Parakeet, as the audio arrives
  (``transcribe_stream``, verified against parakeet-mlx's documentation: ``add_audio`` then ``result.text``), every
  call on the engine's thread, in half-second chunks, with at most twenty waiting; otherwise the whole turn is
  recognized when it ends. A streaming session that can't start falls back to the whole turn.
- Nothing leaves the Mac.
"""

from __future__ import annotations

import gc
import importlib.util
import io
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

log = logging.getLogger(__name__)


class SpeechError(RuntimeError):
    """A recording couldn't be turned into text; the message says why."""


def to_wav16k(audio: bytes, *, ffmpeg: str = "ffmpeg", timeout: float = 60) -> bytes:
    """The recording as 16 kHz mono 16-bit WAV."""
    try:
        done = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", "pipe:0", "-ar", "16000", "-ac", "1",
                               "-sample_fmt", "s16", "-f", "wav", "pipe:1"], input=audio, capture_output=True,
                              timeout=timeout, check=False)
    except FileNotFoundError:
        raise SpeechError("ffmpeg isn't installed: run `brew install ffmpeg`.") from None
    except subprocess.TimeoutExpired:
        raise SpeechError("ffmpeg took too long to read the recording.") from None
    if done.returncode != 0 or len(done.stdout) <= 44:
        raise SpeechError(f"ffmpeg couldn't read the recording: {done.stderr.decode('utf-8', 'replace')[:200]}")
    return done.stdout


def pcm_wav(pcm: bytes, rate: int = 16_000) -> bytes:
    """16-bit mono samples, as they are, in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


class _Worker:
    """One daemon thread that runs every call it's given, in order, and hands back each result as a ``Future``."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._queue: queue.SimpleQueue[tuple[Future[Any], Callable[..., Any], tuple[Any, ...]]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def submit(self, work: Callable[..., Any], *args: Any) -> Future[Any]:
        with self._lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
                self.thread.start()
        future: Future[Any] = Future()
        self._queue.put((future, work, args))
        return future

    def _loop(self) -> None:
        while True:
            future, work, args = self._queue.get()
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(work(*args))
                except BaseException as exc:
                    future.set_exception(exc)


def release_memory() -> None:
    """Hand freed model memory back: Python's garbage first, then MLX's buffer cache if MLX is in use.

    ``mx.clear_cache()`` is MLX's call since 0.24, and ``mx.metal.clear_cache()`` before it (verified in MLX's sources).
    """
    gc.collect()
    mx = sys.modules.get("mlx.core")
    clear = getattr(mx, "clear_cache", None) or getattr(getattr(mx, "metal", None), "clear_cache", None)
    if clear is not None:
        try:
            clear()
        except Exception:
            log.debug("MLX couldn't clear its cache", exc_info=True)


class _Background:
    """Loads a model on its own worker thread and runs every later call there too; ``available`` once it's ready.

    The lifecycle unloads it while Qwen sleeps (``unload``, on that same thread), and any later use loads it again. A
    model that failed to load isn't tried again for a minute, so a missing download doesn't loop.
    """

    name = "engine"
    retry_after = 60.0

    def __init__(self, load: Callable[[], Any]) -> None:
        self._load = load
        self._model: Any = None
        self._ready = threading.Event()
        self._loading = False
        self._failed_at: float | None = None
        self._state = threading.Lock()
        self._worker = _Worker(f"engine-{self.name}")
        self.problem = ""

    def start(self) -> None:
        """Load the model in the background, unless it's loaded, loading, or failed less than a minute ago."""
        with self._state:
            if self._loading or self._model is not None:
                return
            if self._failed_at is not None and time.monotonic() - self._failed_at < self.retry_after:
                return
            self._loading = True
            self._ready.clear()
        self._worker.submit(self._run)

    def unload(self, timeout: float = 30) -> None:
        """Let go of the model on its own thread, and hand MLX's cached memory back to the system (decision 128)."""
        def drop() -> None:
            with self._state:
                self._model = None
                self._ready.clear()
            release_memory()

        self.call(drop, timeout=timeout)

    def wait_ready(self, timeout: float) -> bool:
        """Start loading if needed, then wait; True once the model is ready."""
        self.start()
        return self._ready.wait(timeout) and self._model is not None

    @property
    def loading(self) -> bool:
        return self._loading

    def submit(self, work: Callable[..., Any], *args: Any) -> Future[Any]:
        """Queue ``work`` on the engine's worker thread without waiting (a streaming session's audio)."""
        return self._worker.submit(work, *args)

    def call(self, work: Callable[..., Any], *args: Any, timeout: float = 120) -> Any:
        """Run ``work`` on the engine's worker thread, where its model was loaded, and wait for the result."""
        try:
            return self._worker.submit(work, *args).result(timeout)
        except FutureTimeout:
            raise SpeechError(f"{self.name} took longer than {timeout:.0f} s.") from None

    def _run(self) -> None:
        try:
            self._model = self._load()
            self._failed_at = None
            self.problem = ""
            self.warm_up()
        except Exception as exc:
            self.problem = f"{self.name} couldn't load: {exc}"
            if self._model is None:
                self._failed_at = time.monotonic()
            log.warning("%s", self.problem)
        finally:
            with self._state:
                self._loading = False
            self._ready.set()

    def warm_up(self) -> None:
        return None

    def model(self, wait: float = 60) -> Any:
        self.start()
        self._ready.wait(wait)
        if self._model is None:
            raise SpeechError(self.problem or f"{self.name} is still loading.")
        return self._model

    @property
    def available(self) -> bool:
        return self._ready.is_set() and self._model is not None


class _FileTranscriber(_Background):
    def __init__(self, load: Callable[[], Any], *, ffmpeg: str = "ffmpeg") -> None:
        super().__init__(load)
        self._ffmpeg = ffmpeg

    def transcribe(self, audio: bytes, content_type: str) -> str:
        wav = audio if audio[:4] == b"RIFF" and b"WAVE" in audio[:16] else to_wav16k(audio, ffmpeg=self._ffmpeg)
        model = self.model()
        handle, path = tempfile.mkstemp(suffix=".wav")
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(wav)
            return " ".join(str(self.call(self._text, model, path)).split())
        finally:
            os.unlink(path)

    def _text(self, model: Any, path: str) -> str:
        raise NotImplementedError

    def listen(self) -> TurnAudio | ParakeetStream:
        """One turn's recognition, recognized when the turn ends."""
        return TurnAudio(self.transcribe)


class TurnAudio:
    """One turn's audio (16 kHz mono 16-bit), kept and recognized as a whole when the turn ends.

    With ``peek`` (a recognizer that doesn't fall back or fail loudly), it also glances at the turn so far, in the
    background, once it's 1.5 s long and again each time it has doubled (3, 6, 12 s...): ``partial`` then has words
    while the owner is still speaking, so Qwen shows it heard its name, and the Chat tab has the words as they come
    (decision 40). A glance never holds up the turn, and one still running when the turn ends is ignored."""

    first_peek_seconds = 1.5
    settle_wait = 4.0  # how long ``finish`` waits for the recognition started at the pause before starting over

    def __init__(self, transcribe: Callable[[bytes, str], str], *, most_seconds: float = 300,
                 peek: Callable[[bytes], str] | None = None) -> None:
        self._transcribe = transcribe
        self._pcm = bytearray()
        self._most = int(most_seconds * 32_000)
        self._peek = peek
        self._next_peek = int(self.first_peek_seconds * 32_000)
        self._peeking = self._done = False
        self._latest = ""
        self._lock = threading.Lock()
        self._settle_token = 0
        self._settling = False
        self._settled_text: str | None = None
        self._settled_ready: threading.Event | None = None

    def add(self, pcm: bytes) -> None:
        if len(self._pcm) < self._most:
            self._pcm += pcm
        if self._peek is not None and len(self._pcm) >= self._next_peek:
            with self._lock:
                if self._peeking or self._done:
                    return
                self._peeking = True
                self._next_peek = len(self._pcm) * 2
            threading.Thread(target=self._glance, args=(bytes(self._pcm),), name="turn-peek", daemon=True).start()

    def _glance(self, pcm: bytes) -> None:
        try:
            text = " ".join(str(self._peek(pcm_wav(pcm)) if self._peek is not None else "").split())
        except Exception as exc:  # a glance is only a glance: the whole turn is still recognized at its end
            log.debug("A glance at the turn so far failed: %s", exc)
            text = ""
        with self._lock:
            self._peeking = False
            if text and not self._done:
                self._latest = text

    def partial(self) -> str:
        with self._lock:
            return self._latest

    def settle(self) -> None:
        """The owner paused (decision 48): recognize the turn so far now, in the background and with the quiet
        recognizer (``peek``), so that if this pause ends the turn ``finish`` has its words at once instead of
        starting then. Speaking again (``unsettle``) drops it; a failure or no words means ``finish`` starts over."""
        if self._peek is None:
            return
        with self._lock:
            if self._done or self._settling:  # one at a time: a backlog would hold up the turn's own recognition
                return
            self._settling = True
            self._settle_token += 1
            token, ready = self._settle_token, threading.Event()
            self._settled_text, self._settled_ready = None, ready
        threading.Thread(target=self._settle, args=(bytes(self._pcm), token, ready), name="turn-settle",
                         daemon=True).start()

    def _settle(self, pcm: bytes, token: int, ready: threading.Event) -> None:
        try:
            text = " ".join(str(self._peek(pcm_wav(pcm)) if self._peek is not None else "").split())
        except Exception as exc:
            log.debug("Recognizing the turn at a pause failed: %s", exc)
            text = ""
        with self._lock:
            self._settling = False
            if token == self._settle_token:
                self._settled_text = text
                if text and not self._done:
                    self._latest = text
        ready.set()

    def unsettle(self) -> None:
        """The owner went on after the pause: what was recognized then is no longer the whole turn."""
        with self._lock:
            self._settle_token += 1
            self._settled_text, self._settled_ready = None, None

    def finish(self) -> str:
        with self._lock:
            self._done = True
            ready, token = self._settled_ready, self._settle_token
        if ready is not None and ready.wait(self.settle_wait):
            with self._lock:
                text = self._settled_text if token == self._settle_token else None
            if text:  # the turn ended at the pause it was recognized at: nothing more to do
                return text
        if not self._pcm:
            return ""
        return " ".join(self._transcribe(pcm_wav(bytes(self._pcm)), "audio/wav").split())

    def cancel(self) -> None:
        with self._lock:
            self._done = True
        self._pcm.clear()


class ParakeetStream:
    """One turn recognized as it's spoken, with Parakeet's streaming mode, every call on the engine's own thread."""

    chunk_bytes = 16_000
    most_waiting = 20

    def __init__(self, engine: _Background, model: Any) -> None:
        self._engine = engine
        self._buffer = bytearray()
        self._waiting: list[Future[Any]] = []
        self._latest = ""
        self._warned = False
        self._closed = False
        self._manager: Any = None
        self._stream: Any = None
        engine.call(self._open, model, timeout=30)

    def _open(self, model: Any) -> None:
        self._manager = model.transcribe_stream(context_size=(256, 256))
        self._stream = self._manager.__enter__()

    @staticmethod
    def samples(pcm: bytes) -> Any:
        """16-bit samples as the float array the model takes (on the Mac: MLX)."""
        import mlx.core as mx  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        return mx.array(np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0)

    def add(self, pcm: bytes) -> None:
        self._buffer += pcm
        if len(self._buffer) >= self.chunk_bytes:
            self._send(bytes(self._buffer))
            self._buffer.clear()

    def _send(self, chunk: bytes, *, last: bool = False) -> None:
        self._waiting = [future for future in self._waiting if not future.done()]
        if len(self._waiting) >= self.most_waiting and not last:
            if not self._warned:
                self._warned = True
                log.warning("Speech recognition fell behind the audio, so some of this turn was skipped.")
            return
        self._waiting.append(self._engine.submit(self._feed, chunk))

    def _feed(self, chunk: bytes) -> None:
        if self._closed or self._stream is None:
            return
        self._stream.add_audio(self.samples(chunk))
        self._latest = str(self._stream.result.text)

    def partial(self) -> str:
        """The words so far, without waiting for the newest audio."""
        return " ".join(self._latest.split())

    def finish(self) -> str:
        if self._buffer:
            self._send(bytes(self._buffer), last=True)
            self._buffer.clear()
        return " ".join(str(self._engine.call(self._close, timeout=30)).split())

    def cancel(self) -> None:
        self._buffer.clear()
        self._engine.submit(self._close)

    def _close(self) -> str:
        if self._closed:
            return self._latest
        self._closed = True
        text = str(self._stream.result.text) if self._stream is not None else ""
        if self._manager is not None:
            self._manager.__exit__(None, None, None)
        return text


class ParakeetTranscriber(_FileTranscriber):
    name = "Parakeet"

    def __init__(self, model_name: str, **options: Any) -> None:
        def load() -> Any:
            from parakeet_mlx import from_pretrained  # type: ignore[import-not-found]

            return from_pretrained(model_name)

        super().__init__(load, **options)

    def _text(self, model: Any, path: str) -> str:
        return str(model.transcribe(path).text)

    def listen(self) -> TurnAudio | ParakeetStream:
        """One turn recognized as it's spoken; the whole turn when streaming can't start."""
        model = self.model()
        if callable(getattr(model, "transcribe_stream", None)):
            try:
                return ParakeetStream(self, model)
            except Exception:
                log.exception("Streaming recognition couldn't start, so this turn is recognized when it ends")
        return TurnAudio(self.transcribe)


class WhisperTranscriber(_FileTranscriber):
    name = "Whisper"

    def __init__(self, model_name: str, **options: Any) -> None:
        self._english = model_name.endswith(".en")

        def load() -> Any:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            return WhisperModel(model_name, device="cpu", compute_type="int8")

        super().__init__(load, **options)

    def _text(self, model: Any, path: str) -> str:
        segments, _info = model.transcribe(path, language="en" if self._english else None, vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments)


def choose(engine: str, *, parakeet_model: str, whisper_model: str,
           installed: Callable[[str], bool] | None = None) -> _FileTranscriber | None:
    """The transcriber the settings ask for, or ``None`` when its engine isn't installed (typing still works)."""
    have = installed or (lambda module: importlib.util.find_spec(module) is not None)
    if engine in ("auto", "parakeet") and have("parakeet_mlx"):
        return ParakeetTranscriber(parakeet_model)
    if engine in ("auto", "whisper") and have("faster_whisper"):
        return WhisperTranscriber(whisper_model)
    return None
