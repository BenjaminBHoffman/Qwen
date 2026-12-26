"""Voice ID for spoken approvals (decision 24 in docs/DESIGN.md): once you enrol, a "yes" said aloud approves
something only if it sounds like you.

How: enrolment takes one recording of about 12 seconds, cuts it into 3-second windows (skipping near-silent ones),
asks speech-server for each window's voiceprint (neural.py), and keeps their average, normalised, in
``data/voiceprint.json`` (chmod 600). A check compares the voiceprint of the turn that said "yes" with it by cosine
similarity against ``voice.voice_id_threshold``.

What it is not: a voiceprint measures how alike voices sound, not who is speaking, and a recording of you can pass.
So it is an extra check on spoken approvals, never the only one: the app's buttons and paired devices still work,
and a failed or impossible check (too short, server down) refuses the spoken approval and says to use the app.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Protocol

from ..util.fsutil import PRIVATE, read_json, write_json

RATE = 16_000
WINDOW_SECONDS = 3.0
MIN_CHECK_SECONDS = 1.0


class Embedder(Protocol):
    def embed(self, pcm16: bytes) -> list[float] | None: ...


class VoiceIDError(ValueError):
    """Enrolment that can't be done as given; the message says what to do."""


def _normalised(vector: list[float]) -> list[float]:
    size = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / size for value in vector]


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    return sum(x * y for x, y in zip(_normalised(a), _normalised(b), strict=True))


def _loudness(pcm16: bytes) -> float:
    if len(pcm16) < 2:
        return 0.0
    count = len(pcm16) // 2
    total = 0
    for index in range(0, count * 2, 2 * 8):
        sample = int.from_bytes(pcm16[index:index + 2], "little", signed=True)
        total += sample * sample
    return math.sqrt(total / max(1, count // 8)) / 32768.0


class VoiceID:
    def __init__(self, path: Path, embedder: Embedder, *, threshold: float = 0.55) -> None:
        self.path, self.embedder, self.threshold = path, embedder, threshold

    @property
    def enrolled(self) -> bool:
        return bool(self._stored().get("embedding"))

    def status(self) -> dict[str, Any]:
        stored = self._stored()
        return {"enrolled": bool(stored.get("embedding")), "enrolled_at": stored.get("enrolled_at", 0),
                "windows": stored.get("windows", 0), "consistency": stored.get("consistency", 0.0),
                "threshold": self.threshold}

    def enroll(self, pcm16: bytes) -> dict[str, Any]:
        """Enrol from one recording (16 kHz mono 16-bit, at least 8 seconds of you speaking)."""
        window = int(WINDOW_SECONDS * RATE) * 2
        pieces = [pcm16[start:start + window] for start in range(0, len(pcm16) - window + 1, window)]
        spoken = [piece for piece in pieces if _loudness(piece) > 0.01]
        if len(spoken) < 2:
            raise VoiceIDError("That recording was too short or too quiet; read the passage aloud for about 12 "
                               "seconds, close to the Mac.")
        prints = [vector for piece in spoken if (vector := self.embedder.embed(piece))]
        if len(prints) < 2:
            raise VoiceIDError("Voiceprints couldn't be made; check that speech-server runs (`qwenbot doctor`).")
        mean = _normalised([sum(values) / len(prints) for values in zip(*prints, strict=True)])
        consistency = sum(cosine(vector, mean) for vector in prints) / len(prints)
        write_json(self.path, {"embedding": mean, "windows": len(prints), "consistency": round(consistency, 3),
                               "enrolled_at": time.time()}, mode=PRIVATE)
        return self.status()

    def check(self, pcm16: bytes) -> tuple[bool, float, str]:
        """Whether ``pcm16`` sounds like the enrolled voice: (ok, similarity, reason)."""
        stored = self._stored().get("embedding")
        if not stored:
            return True, 1.0, "Voice ID isn't set up."
        if len(pcm16) < int(MIN_CHECK_SECONDS * RATE) * 2:
            return False, 0.0, "That was too short to recognise your voice."
        vector = self.embedder.embed(pcm16)
        if not vector:
            return False, 0.0, "Your voice couldn't be checked right now."
        score = cosine(vector, stored)
        if score >= self.threshold:
            return True, score, "It sounds like you."
        return False, score, "That didn't sound like your enrolled voice."

    def similarity(self, pcm16: bytes) -> float | None:
        """How alike ``pcm16`` and the enrolled voice sound (cosine), or ``None`` when that can't be said: no
        voiceprint, too short a clip, or no voiceprint made for it. Used to tell the owner from the TV and other
        people in a conversation (decision 47), where a wrong guess costs a reply, not an approval."""
        stored = self._stored().get("embedding")
        if not stored or len(pcm16) < int(MIN_CHECK_SECONDS * RATE) * 2:
            return None
        vector = self.embedder.embed(pcm16)
        return cosine(vector, stored) if vector else None

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    def _stored(self) -> dict[str, Any]:
        data = read_json(self.path, {})
        return data if isinstance(data, dict) else {}
