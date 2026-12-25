"""Speech on the Neural Engine, through speech-swift's ``speech-server`` (Apache 2.0; ``brew install speech``;
decision 23 in docs/DESIGN.md), so the GPU is left to the two language models.

Endpoints used (verified against soniqo's documentation; live checks in docs/HANDOFF.md):
- ``GET /health`` answers ``{"status": "ok"}``.
- ``POST /v1/audio/transcriptions`` (multipart ``file``, ``model``, ``language``): on Apple, the ``model`` alias picks
  the local engine; ``parakeet`` asks for Parakeet TDT on the Neural Engine. If the server doesn't know that alias,
  ``POST /transcribe`` (a WAV body; Qwen3-ASR) is used instead, and the choice is remembered.
- ``POST /speak`` with ``{"text", "engine": "kokoro", "language", "voice"}`` answers a WAV; speech-swift runs Kokoro
  through Core ML on the Neural Engine.
- ``POST /embed-speaker`` with a WAV body answers a 256-number voiceprint (WeSpeaker), for voice ID (voiceid.py).

Guarantees: the server binds 127.0.0.1 (its default) and is this core's child; every engine here falls back to the
in-process GPU engine (speech.py, tts.py) when the server isn't installed, won't start, or fails a request, and says
which it's using (``engine``). Cloned persona voices stay on the GPU (Qwen3-TTS through mlx-audio), because the
server's cloning isn't documented.
"""

from __future__ import annotations

import json
import logging
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..util import net
from ..util.procs import which
from .speech import TurnAudio, pcm_wav, to_wav16k

log = logging.getLogger(__name__)


class SpeechServer:
    def __init__(self, port: int, log_file: Path, *, binary: str | None = None,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self.port, self.log_file = port, log_file
        self.binary = binary or which("speech-server")
        self._popen = popen
        self._process: Any = None
        self._lock = threading.Lock()
        self.problem = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def installed(self) -> bool:
        return self.binary is not None

    def healthy(self) -> bool:
        try:
            response = net.request("GET", f"{self.url}/health", timeout=2)
            return response.status == 200 and (response.json() or {}).get("status") == "ok"
        except (net.NetError, ValueError):
            return False

    def start(self, wait: float = 20.0) -> bool:
        with self._lock:
            if self.healthy():
                return True
            if self.binary is None:
                self.problem = "speech-swift isn't installed (brew install speech); speech runs on the GPU."
                return False
            if self._process is None or self._process.poll() is not None:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_file, "ab") as out:
                    self._process = self._popen([self.binary, "--port", str(self.port)], stdin=subprocess.DEVNULL,
                                                stdout=out, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if self.healthy():
                    self.problem = ""
                    return True
                if self._process.poll() is not None:
                    break
                time.sleep(0.25)
            self.problem = f"speech-server didn't start; its log is {self.log_file}."
            return False

    def stop(self) -> None:
        with self._lock:
            process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()

    def post(self, path: str, body: bytes, content_type: str, timeout: float = 60) -> net.HttpResponse:
        return net.request("POST", f"{self.url}{path}", body=body, timeout=timeout,
                           headers={"Content-Type": content_type}, max_bytes=50 * 1024 * 1024)


def multipart(fields: dict[str, str], file_name: str, data: bytes, kind: str) -> tuple[bytes, str]:
    boundary = "qwen" + secrets.token_hex(12)
    parts = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{file_name}\"\r\n"
                 f"Content-Type: {kind}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class NeuralTranscriber:
    """Recognition on the Neural Engine, falling back to the in-process recognizer (made only when it's needed)."""

    name = "Parakeet (Neural Engine)"

    def __init__(self, server: SpeechServer, *, fallback: Callable[[], Any] | None = None,
                 language: str = "en") -> None:
        self.server, self._make_fallback, self.language = server, fallback, language
        self._fallback: Any = None
        self._route = "openai"
        self.engine = "neural-engine"

    # The lifecycle's engine protocol --------------------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self.engine == "neural-engine" or (self._fallback is not None and self._fallback.available)

    @property
    def loading(self) -> bool:
        return False

    @property
    def problem(self) -> str:
        return self.server.problem

    def start(self) -> None:
        if not self.server.start():
            self._use_fallback()

    def wait_ready(self, timeout: float) -> bool:
        return self.available

    def unload(self, timeout: float = 30) -> None:
        if self._fallback is not None:
            self._fallback.unload(timeout)

    # Recognition ----------------------------------------------------------------------------------------------
    def listen(self) -> Any:
        if self.engine != "neural-engine" and self._fallback is not None:
            return self._fallback.listen()
        return TurnAudio(self.transcribe, peek=self.glance)

    def glance(self, wav: bytes) -> str:
        """The turn so far, recognized on the Neural Engine, for the words shown while the owner still speaks. A failure
        here is quiet and changes nothing: it's the turn's own recognition, at its end, that falls back to the GPU."""
        if self.engine != "neural-engine":
            return ""
        try:
            return self._server_text(wav)
        except (net.NetError, ValueError, RuntimeError):
            return ""

    def transcribe(self, audio: bytes, content_type: str) -> str:
        wav = audio if content_type in ("audio/wav", "audio/x-wav") and audio[:4] == b"RIFF" else to_wav16k(audio)
        if self.engine == "neural-engine":
            try:
                return self._server_text(wav)
            except (net.NetError, ValueError, RuntimeError) as exc:
                log.warning("Neural Engine recognition failed (%s); using the GPU recognizer.", exc)
                self._use_fallback()
        if self._fallback is None:
            raise RuntimeError("No speech recognizer is available.")
        return self._fallback.transcribe(wav, "audio/wav")

    def _server_text(self, wav: bytes) -> str:
        if self._route == "openai":
            body, kind = multipart({"model": "parakeet", "language": self.language, "response_format": "json"},
                                   "turn.wav", wav, "audio/wav")
            response = self.server.post("/v1/audio/transcriptions", body, kind)
            if response.status == 200:
                return str((response.json() or {}).get("text") or "").strip()
            if response.status in (400, 404, 422):
                log.info("speech-server doesn't know the parakeet alias (%s); using /transcribe.", response.status)
                self._route = "transcribe"
            else:
                raise RuntimeError(f"speech-server answered {response.status}")
        response = self.server.post("/transcribe", wav, "audio/wav")
        if response.status != 200:
            raise RuntimeError(f"speech-server answered {response.status}")
        return str((response.json() or {}).get("text") or "").strip()

    def _use_fallback(self) -> None:
        self.engine = "gpu"
        if self._fallback is None and self._make_fallback is not None:
            self._fallback = self._make_fallback()
            if self._fallback is not None:
                self._fallback.start()


DEFAULT_VOICE = "af_heart"


class NeuralKokoro:
    """Kokoro on the Neural Engine, shaped like tts.KokoroSpeaker so PersonaSpeaker can use it unchanged."""

    name = "Kokoro (Neural Engine)"

    def __init__(self, server: SpeechServer, *, voice: str = "af_heart", speed: float = 1.0,
                 fallback: Callable[[], Any] | None = None) -> None:
        self.server, self.voice, self.speed = server, voice, speed
        self._make_fallback = fallback
        self._fallback: Any = None
        self.engine = "neural-engine"
        self._route = "openai"  # /v1/audio/speech, which honours the voice and speed; "speak" on older servers
        self._missing: set[str] = set()  # voices this server turned out not to have

    @property
    def available(self) -> bool:
        return self.engine == "neural-engine" or (self._fallback is not None and self._fallback.available)

    @property
    def loading(self) -> bool:
        return self._fallback is not None and self._fallback.loading

    @property
    def problem(self) -> str:
        return self.server.problem

    def start(self) -> None:
        if not self.server.start():
            self._use_fallback()

    def wait_ready(self, timeout: float) -> bool:
        if self.engine != "neural-engine" and self._fallback is not None:
            return self._fallback.wait_ready(timeout)
        return True

    def unload(self, timeout: float = 30) -> None:
        if self._fallback is not None:
            self._fallback.unload(timeout)

    @property
    def voice_problem(self) -> str:
        """The current voice, when the server turned out not to have it ("" when it has)."""
        if self.voice not in self._missing:
            return ""
        return f"speech-server has no {self.voice} voice; speaking as {DEFAULT_VOICE}"

    def _speech(self, text: str) -> bytes | None:
        """A WAV from speech-server. Its OpenAI-shaped /v1/audio/speech honours the persona's voice and speed (the
        older /speak spoke every persona in the server's default voice: decision 35); a server without that route
        gets /speak, and a voice the server lacks falls back to the default voice, said once."""
        if self._route == "openai":
            voice = DEFAULT_VOICE if self.voice in self._missing else self.voice
            response = self.server.post("/v1/audio/speech", json.dumps(
                {"model": "tts-1", "input": text, "voice": voice, "response_format": "wav",
                 "speed": round(float(self.speed), 2)}).encode(), "application/json")
            if response.status == 200 and response.body[:4] == b"RIFF":
                return response.body
            if response.status in (400, 422) and voice != DEFAULT_VOICE:
                self._missing.add(voice)
                log.warning("%s (it answered %s).", self.voice_problem, response.status)
                return self._speech(text)
            if response.status != 404:
                log.warning("speech-server couldn't speak (%s); using the GPU voice.", response.status)
                return None
            log.info("speech-server has no /v1/audio/speech; using /speak, which may ignore the voice.")
            self._route = "speak"
        body = json.dumps({"text": text, "engine": "kokoro", "language": "en", "voice": self.voice}).encode()
        response = self.server.post("/speak", body, "application/json")
        if response.status == 200 and response.body[:4] == b"RIFF":
            return response.body
        log.warning("speech-server couldn't speak (%s); using the GPU voice.", response.status)
        return None

    def wav(self, text: str) -> bytes | None:
        if self.engine == "neural-engine":
            try:
                audio = self._speech(text)
                if audio is not None:
                    return audio
            except net.NetError as exc:
                log.warning("speech-server didn't answer (%s); using the GPU voice.", exc)
            self._use_fallback()
        if self._fallback is None:
            return None
        self._fallback.voice = self.voice
        return self._fallback.wav(text)

    def _use_fallback(self) -> None:
        self.engine = "gpu"
        if self._fallback is None and self._make_fallback is not None:
            self._fallback = self._make_fallback()
            if self._fallback is not None:
                self._fallback.voice = self.voice
                self._fallback.start()


class SpeakerEmbedder:
    """Voiceprints from speech-server's WeSpeaker model: 256 numbers per clip."""

    def __init__(self, server: SpeechServer) -> None:
        self.server = server

    def embed(self, pcm16: bytes) -> list[float] | None:
        if not pcm16 or not self.server.start():
            return None
        try:
            response = self.server.post("/embed-speaker", pcm_wav(pcm16), "audio/wav", timeout=60)
            values = response.json() if response.status == 200 else None
        except (net.NetError, ValueError):
            return None
        if isinstance(values, dict):
            values = values.get("embedding")
        if not isinstance(values, list) or len(values) < 16:
            return None
        return [float(value) for value in values]
