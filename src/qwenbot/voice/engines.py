"""The speech engines the voice server needs, as three small interfaces (NFR-8.2, NFR-9.1).

Why: speech recognition (Parakeet, or Whisper as the fallback), the natural voice (Kokoro), and the wake word
(openWakeWord) are heavy, Mac-specific libraries. The server depends only on these interfaces, so it can be built and
tested with stand-ins, and each engine's adapter (``speech.py``, ``tts.py``, ``wakeword.py``) stays the one place that
knows its library.

Guarantees: ``wav_bytes`` writes 16-bit mono PCM WAV, the format the window plays and Kokoro's adapter returns
(24 kHz by default).
"""

from __future__ import annotations

import io
import sys
import wave
from array import array
from collections.abc import Iterable
from typing import Protocol


class Transcriber(Protocol):
    """Speech to text, on the Mac. ``content_type`` is the recording's type, such as ``audio/webm``."""

    available: bool

    def transcribe(self, audio: bytes, content_type: str) -> str: ...


class Speaker(Protocol):
    """Text to a WAV of one sentence, or ``None`` when that sentence couldn't be voiced."""

    available: bool

    def wav(self, text: str) -> bytes | None: ...


class WakeDetector(Protocol):
    """Feed 16 kHz, 16-bit mono audio for one browser session; returns the score and whether the phrase was heard."""

    def feed(self, session: str, pcm16: bytes) -> tuple[float, bool]: ...


def wav_bytes(samples: Iterable[float], rate: int = 24_000) -> bytes:
    """Float samples in -1..1 as a 16-bit mono WAV."""
    pcm = array("h", (int(max(-1.0, min(1.0, float(sample))) * 32767) for sample in samples))
    if sys.byteorder == "big":
        pcm.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    return buffer.getvalue()
