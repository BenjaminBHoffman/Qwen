"""The clips the wake phrase is trained and tested on: said by macOS's own voices, and recorded (ported from the old
project, with the phrase now a setting).

Layout, under the home folder's ``data/wakeword``:
- ``generated/positive`` and ``generated/negative``: written by ``qwenbot wakeword clips`` with ``say``, which writes
  16 kHz, 16-bit WAV with ``-o FILE --file-format=WAVE --data-format=LEI16@16000`` (verified against say's manual
  page), for every English voice installed: the phrase at three speaking rates, similar phrases and ordinary speech at
  one;
- ``recorded/positive``, ``recorded/negative``, and ``recorded/background``: the owner's own (``qwenbot wakeword
  record``, or any audio file dropped there; other formats are converted with ffmpeg).

Guarantees:
- Generating is idempotent: a clip that exists is kept, so running it again only adds what's missing.
- The split between training and testing is fixed by each clip's name: a quarter of the voices, and a third of the
  recordings, are held out, so ``qwenbot wakeword test`` measures clips the model never saw, from voices it never
  heard.
- Mixing stays in 16-bit range: samples are clipped, never wrapped.
"""

from __future__ import annotations

import io
import re
import subprocess
import wave
import zlib
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from .speech import to_wav16k

SOUNDS_LIKE = "kwen wake up"
RATE = 16_000
RATES = (160, 200, 240)
KINDS = ("positive", "negative", "background")
KNOWN_NEAR_MISSES = {
    "kwen wake up": (
        "when", "queen", "Gwen", "kwen", "wake up", "when we wake up", "when you wake up", "queen wake up",
        "Gwen wake up", "when wake up", "then wake up", "Owen wake up", "Quinn wake up", "Ben wake up", "Wren wake up",
        "keen wake up", "kwen make up", "kwen take up", "kwen break up", "kwen, what's up", "Gwen, what's up",
        "seven wake up", "when we woke up", "time to wake up", "please wake up", "wake up kwen", "queen awake",
        "when it's up", "Kevin wake up", "Gwendolyn",
    ),
}
NEAR = ("human", "lemon", "woman", "Newman", "Luke", "Lou", "lemur", "Ruben", "moon", "queen", "Gwen", "when")
GENERIC = ("hey", "hey there", "hey you", "okay then", "hey, listen", "hey man", "hey, look", "hello", "hey, hold on")


def negatives_for(phrase: str) -> tuple[str, ...]:
    """Near misses for a phrase: the old project's tested list for "kwen wake up"; for any other phrase, its last
    word alone, its first words with similar-sounding names, and ordinary openings, so the model learns the name."""
    known = KNOWN_NEAR_MISSES.get(" ".join(phrase.lower().split()))
    if known:
        return known
    words = phrase.strip().split()
    name, lead = (words[-1], " ".join(words[:-1])) if words else ("", "")
    near = tuple(f"{lead} {word}".strip() for word in NEAR if word.lower() != name.lower())
    return tuple(dict.fromkeys((name, f"{name} please", *near, *GENERIC)))


SPEECH = (
    "Could you put the kettle on before the meeting starts?",
    "The train to the city leaves at a quarter past eight.",
    "I think we should repaint the kitchen a lighter color.",
    "Remind me to call the dentist about the appointment.",
    "We went for a long walk by the river this weekend.",
    "The quarterly numbers look better than we expected.",
    "Can you turn the music down a little, please?",
    "When the queen arrived, everyone stood up at once.",
    "Gwen said the weather would clear up by the afternoon.",
    "Wake me when the movie is over, would you?",
)
_VOICE = re.compile(r"^(?P<name>\S.*?)\s+(?P<locale>[a-z]{2,3}[_-][A-Za-z0-9]{2,4})\s+#")


def folder(data: Path) -> Path:
    return Path(data) / "wakeword"


def voices(say: str, *, run: Callable[..., Any] = subprocess.run) -> list[str]:
    """The installed English voices, from ``say -v '?'`` (lines such as "Samantha   en_US   # Hello!")."""
    done = run([say, "-v", "?"], capture_output=True, text=True, timeout=60, check=False)
    found = []
    for line in str(done.stdout or "").splitlines():
        match = _VOICE.match(line)
        if match and match["locale"].lower().startswith("en"):
            found.append(match["name"].strip())
    return list(dict.fromkeys(found))


def plan(sounds_like: str = SOUNDS_LIKE) -> list[tuple[str, str, tuple[int, ...]]]:
    """(kind, text, rates) for every clip one voice says."""
    said = sounds_like.strip()
    first, _, rest = said.partition(" ")
    positives = dict.fromkeys((said, f"{said}!", f"{first}, {rest}" if rest else said, f"{said}?"))
    return ([("positive", text, RATES) for text in positives]
            + [("negative", text, (200,)) for text in (*negatives_for(said), *SPEECH)])


def generate(data: Path, *, say: str, chosen: Sequence[str], sounds_like: str = SOUNDS_LIKE,
             run: Callable[..., Any] = subprocess.run, workers: int = 4) -> tuple[int, int]:
    """Have each voice say each clip that's missing; returns how many were written and how many were already there."""
    base = folder(data) / "generated"
    jobs: list[tuple[str, int, str, Path]] = []
    kept = 0
    for voice in chosen:
        for kind, text, rates in plan(sounds_like):
            for rate in rates:
                tag = zlib.crc32(text.encode("utf-8")) % 10_000
                path = base / kind / f"{_slug(voice)}__{rate}__{_slug(text)}-{tag:04d}.wav"
                if path.exists():
                    kept += 1
                else:
                    jobs.append((voice, rate, text, path))
    for kind in ("positive", "negative"):
        (base / kind).mkdir(parents=True, exist_ok=True)

    def make(job: tuple[str, int, str, Path]) -> bool:
        voice, rate, text, path = job
        partial = path.with_suffix(".part.wav")
        done = run([say, "-v", voice, "-r", str(rate), "-o", str(partial), "--file-format=WAVE",
                    "--data-format=LEI16@16000", text], capture_output=True, text=True, timeout=120, check=False)
        if done.returncode != 0 or not partial.exists():
            partial.unlink(missing_ok=True)
            return False
        partial.replace(path)
        return True

    with ThreadPoolExecutor(max_workers=workers) as pool:
        written = sum(pool.map(make, jobs))
    return written, kept


def clips(data: Path, source: str, kind: str) -> list[Path]:
    """The clips of one kind (positive, negative, background) from ``generated`` or ``recorded``."""
    path = folder(data) / source / kind
    if not path.is_dir():
        return []
    return sorted(item for item in path.iterdir() if item.is_file() and not item.name.endswith(".part.wav")
                  and not item.name.startswith("."))


def held_out(path: Path) -> bool:
    """Whether a clip is kept for testing: by voice for generated clips, by name for recordings."""
    generated = "__" in path.name
    key = path.name.split("__", 1)[0] if generated else path.stem
    return zlib.crc32(key.encode("utf-8")) % (4 if generated else 3) == 0


def read(path: Path) -> np.ndarray:
    """A clip as 16 kHz mono 16-bit samples, converted with ffmpeg when it's in another format."""
    data = Path(path).read_bytes()
    try:
        return _pcm(data)
    except (wave.Error, EOFError, ValueError):
        return _pcm(to_wav16k(data))


def write(path: Path, samples: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(RATE)
        clip.writeframes(np.asarray(samples, dtype="<i2").tobytes())


def place(phrase: np.ndarray, bed: np.ndarray, rng: np.random.Generator, *, lead: float = 1.5, tail: float = 0.4,
          snr_db: tuple[float, float] = (6.0, 24.0)) -> tuple[np.ndarray, int]:
    """A phrase over a stretch of background, at a random loudness: the audio, and where the phrase ends."""
    lead_n, tail_n = int(lead * RATE), int(tail * RATE)
    bed_part = _stretch(bed, lead_n + len(phrase) + tail_n, rng)
    voice = phrase.astype(np.float32)
    bed_rms, voice_rms = _rms(bed_part), _rms(voice)
    if bed_rms > 0 and voice_rms > 0:
        bed_part *= (voice_rms / bed_rms) / (10 ** (rng.uniform(*snr_db) / 20))
    bed_part[lead_n: lead_n + len(voice)] += voice
    gain = 10 ** (rng.uniform(-6.0, 3.0) / 20)
    return np.clip(bed_part * gain, -32768, 32767).astype(np.int16), lead_n + len(phrase)


def _pcm(data: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(data)) as clip:
        if (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("not 16 kHz mono 16-bit")
        return np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2").astype(np.int16)


def _stretch(bed: np.ndarray, length: int, rng: np.random.Generator) -> np.ndarray:
    if len(bed) == 0:
        return rng.normal(0.0, 30.0, length).astype(np.float32)
    tiled = np.tile(bed.astype(np.float32), -(-length // len(bed)) + 1)
    start = int(rng.integers(0, len(bed)))
    return tiled[start: start + length].copy()


def _rms(samples: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64)))) if len(samples) else 0.0


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "clip"
