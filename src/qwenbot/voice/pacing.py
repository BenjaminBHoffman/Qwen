"""A steady pace (decision 58).

Found on the owner's Mac (December 2026): Qwen paused awkwardly mid-sentence and between sentences. Three causes:
each sentence was voiced alone, so a short one ("Sure.", or a reply's first clause, decision 49) followed by a long
one left the speakers waiting while the long one was made; each sentence's audio kept the voice's own lead-in and
tail of silence, so two of them met with a gap that depended on the voice, not the words; and sentences that had
already arrived were still made one by one. Now (voice.steady_pace, on):

- what has arrived is said together, as much as the voice can make before what's playing ends (``Pacer.take``:
  it learns how fast this voice is), up to 260 characters, which some voices garble beyond;
- a reply's first clause waits a moment for the rest when the voice is slow (it's said alone only when the voice is
  quick enough to make the rest while it plays);
- each piece's silence is trimmed to a few milliseconds, then the pause a person makes is added: longer after a
  question, shorter after a clause (``tidy``, ``pause_after``).
"""

from __future__ import annotations

import io
import wave
from collections.abc import Sequence

SENTENCE_PAUSE = 0.26  # seconds of silence after a sentence
QUESTION_PAUSE = 0.32
EXCLAIM_PAUSE = 0.28
CLAUSE_PAUSE = 0.14  # after a clause said on its own ("Okay, so tomorrow looks good,")
EDGE_KEEP = 0.025  # of the voice's own silence, kept at each end before the pause is added
QUIET = 0.012  # below this share of full scale, a sample is silence
MAX_CHUNK_CHARS = 260
MARGIN = 0.15  # seconds of safety: a piece should be ready this long before what plays ends
CLAUSE_HOLD = 0.8  # how long a first clause waits for the rest of its sentence, with a slow voice
SLOW_RTF = 0.3  # a voice taking longer than this per second of audio is slow
_ENDINGS = (".", "!", "?", "\u2026")


def ends_sentence(text: str) -> bool:
    return text.rstrip().rstrip("\"')]\u201d\u2019").endswith(_ENDINGS)


def pause_after(text: str) -> float:
    """The pause a person makes after ``text``: by how it ends."""
    end = text.rstrip().rstrip("\"')]\u201d\u2019")
    if end.endswith("?"):
        return QUESTION_PAUSE
    if end.endswith("!"):
        return EXCLAIM_PAUSE
    if end.endswith(_ENDINGS):
        return SENTENCE_PAUSE
    return CLAUSE_PAUSE


def tidy(wav: bytes, pause: float, *, keep: float = EDGE_KEEP) -> bytes:
    """``wav`` (16-bit mono) with the voice's own silence at each end trimmed to ``keep`` seconds, then ``pause``
    seconds of silence after it. Anything else, or a clip that's all silence, comes back as it was."""
    try:
        with wave.open(io.BytesIO(wav)) as clip:
            params = clip.getparams()
            frames = clip.readframes(clip.getnframes())
    except (wave.Error, EOFError):
        return wav
    if params.sampwidth != 2 or params.nchannels != 1 or not frames:
        return wav
    bounds = _sound_bounds(frames)
    if bounds is None:
        return wav
    rate, count = params.framerate, len(frames) // 2
    start = max(0, bounds[0] - int(keep * rate))
    end = min(count, bounds[1] + int(keep * rate))
    body = frames[start * 2:end * 2] + b"\x00\x00" * int(max(0.0, pause) * rate)
    out = io.BytesIO()
    with wave.open(out, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(body)
    return out.getvalue()


def _sound_bounds(frames: bytes) -> tuple[int, int] | None:
    """The first and last sample (exclusive) louder than QUIET, or None when there's none."""
    limit = int(32767 * QUIET)
    try:
        import numpy as np

        loud = np.flatnonzero(np.abs(np.frombuffer(frames, dtype="<i2").astype(np.int32)) > limit)
        return (int(loud[0]), int(loud[-1]) + 1) if loud.size else None
    except ImportError:  # without numpy: every fourth sample is close enough
        import array
        import sys

        samples = array.array("h")
        samples.frombytes(frames)
        if sys.byteorder == "big":
            samples.byteswap()
        loud_at = [index for index in range(0, len(samples), 4) if abs(samples[index]) > limit]
        return (loud_at[0], min(len(samples), loud_at[-1] + 4)) if loud_at else None


class Pacer:
    """How fast this voice makes audio, learned as it speaks, and from that how much to say at once."""

    def __init__(self, *, rtf: float = 0.15, chars_per_second: float = 14.0) -> None:
        self.rtf = rtf  # seconds to make one second of audio
        self.chars_per_second = chars_per_second  # how much text one second of audio says
        self.measured = False  # until a voice has made audio, nothing is said together

    def record(self, text: str, seconds: float, took: float) -> None:
        if seconds <= 0.2 or not text:
            return
        self.rtf = 0.7 * self.rtf + 0.3 * max(0.0, took / seconds)
        self.measured = True
        self.chars_per_second = 0.8 * self.chars_per_second + 0.2 * max(5.0, min(30.0, len(text) / seconds))

    def making(self, chars: int) -> float:
        """About how long the voice takes to make ``chars`` characters of speech."""
        return chars / self.chars_per_second * self.rtf

    def slow(self) -> bool:
        return self.rtf > SLOW_RTF

    def take(self, texts: Sequence[str], ahead: float) -> int:
        """How many of ``texts`` to say together, with ``ahead`` seconds still to play: at least one, and more only
        while the voice can make them before what plays ends, up to MAX_CHUNK_CHARS."""
        count, total = 1, len(texts[0]) if texts else 0
        while self.measured and count < len(texts):
            size = total + 1 + len(texts[count])
            if size > MAX_CHUNK_CHARS or self.making(size) > ahead - MARGIN:
                break
            count, total = count + 1, size
        return count
