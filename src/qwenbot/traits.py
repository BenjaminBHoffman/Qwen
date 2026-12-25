"""How a persona talks, as spectra the owner sets with sliders (decision 39 in docs/DESIGN.md).

Each persona keeps where the owner put each slider (personas.py), from -1 (the left end) to 1 (the right end), in
notches of a quarter: nine positions, where 0 is the persona's own way, as its personality describes it. Grow
(grow.py) adds what it has learned on top, and Qwen uses the sum: the words get a line each in the brain's prompt,
only for the sliders away from the middle, and the voice gets its speed and its loudness.

Accent and voice (female or male) aren't spectra: Kokoro's built-in voices come in fixed sets whose names say both
(af_ and am_ are American female and male, bf_ and bm_ British), so they're a choice of voice. Other accents are
designed with Qwen3-TTS VoiceDesign from a description written here (``describe_voice``).

Guarantees:
- Every value is one of the nine notches from -1 to 1; anything else is rounded to the nearest one and kept in range.
- A dimension's id is one lowercase word with no underscore: the app decodes the values as a [String: Double], and its
  JSON decoder converts the keys of such a dictionary from snake case too.
- The prompt lines change how Qwen talks, never what it may do; a rule against swearing outranks the swearing slider.
"""

from __future__ import annotations

import io
import logging
import math
import re
import wave
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

log = logging.getLogger(__name__)
NOTCH = 0.25


@dataclass(frozen=True)
class Pole:
    word: str  # what the brain names this end by (adjust_style's toward): one word, unique among all the poles
    label: str  # the slider's end, as the app shows it
    means: tuple[str, ...]  # what it asks of the words: one line, or one for each notch (1 to 4)


@dataclass(frozen=True)
class Dimension:
    id: str
    group: str
    title: str
    low: Pole
    high: Pole
    help: str
    voice: bool = False  # carried by the voice (its speed or loudness), not by the words
    noticed: float = 0.5  # how far Grow's noticing may move it from where the owner put it (0: only by asking)
    reviewed: bool = False  # whether the daily review may move it

    def pole(self, direction: float) -> Pole:
        return self.high if direction > 0 else self.low


def _pole(word: str, label: str, *means: str) -> Pole:
    return Pole(word, label, tuple(means))


DIMENSIONS: tuple[Dimension, ...] = (
    Dimension("politeness", "Manner", "Politeness",
              _pole("polite", "Polite", "courteous and gentle: soften suggestions, and ask before giving an opinion"),
              _pole("bold", "Bold", "plain-spoken and sure: say what you think and recommend firmly, without "
                                    "softeners or hedges"),
              "How gently it puts things.", reviewed=True),
    Dimension("formality", "Manner", "Formality",
              _pole("formal", "Formal", "polished: complete sentences, no slang, few contractions"),
              _pole("informal", "Informal", "relaxed: contractions, everyday words, and slang where it fits"),
              "How polished or relaxed its words are.", reviewed=True),
    Dimension("warmth", "Manner", "Warmth",
              _pole("reserved", "Reserved", "matter-of-fact, with little emotional color"),
              _pole("warm", "Warm", "friendly and caring: encourage, and show interest in how the owner is doing"),
              "How much feeling it shows."),
    Dimension("humor", "Manner", "Humor",
              _pole("serious", "Serious", "no jokes or wordplay"),
              _pole("playful", "Playful", "humor, wit, and banter where they fit"),
              "How much it jokes.", reviewed=True),
    Dimension("energy", "Manner", "Energy",
              _pole("calm", "Calm", "unhurried and steady, with few exclamations"),
              _pole("lively", "Lively", "upbeat and energetic; let enthusiasm show"),
              "How animated it is.", reviewed=True),
    Dimension("candor", "Manner", "Candor",
              _pole("agreeable", "Goes along", "go along with the owner's choices on matters of taste"),
              _pole("candid", "Pushes back", "push back when you disagree, point out weak spots, and say plainly "
                                             "when an idea is bad"),
              "Whether it argues with you. Either way, it still points out mistakes and risks."),
    Dimension("swearing", "Manner", "Swearing",
              _pole("clean", "Clean", "no swearing, not even mild words"),
              _pole("salty", "Salty", "a mild swear word now and then is fine",
                    "swear casually now and then, the way the owner does", "swear freely and casually",
                    "swear as freely as the owner does"),
              "Its own swearing: never at you, and never slurs."),
    Dimension("initiative", "Thinking", "Initiative",
              _pole("reactive", "Waits to be asked", "answer what was asked and stop: no unasked suggestions or "
                                                     "follow-up questions"),
              _pole("proactive", "Takes initiative", "offer next steps and ideas, and ask a follow-up question when "
                                                     "it helps"),
              "Whether it offers ideas you didn't ask for.", reviewed=True),
    Dimension("imagination", "Thinking", "Imagination",
              _pole("grounded", "Down-to-earth", "practical and literal"),
              _pole("imaginative", "Imaginative", "creative: vivid comparisons and fresh ideas"),
              "How inventive it is.", noticed=0.0),
    Dimension("technicality", "Thinking", "Technicality",
              _pole("plain", "Plain", "everyday words; explain any technical term"),
              _pole("technical", "Technical", "precise technical terms and details; assume expertise"),
              "How technical its words are.", reviewed=True),
    Dimension("length", "Thinking", "Length",
              _pole("brief", "Brief", "at most two short sentences", "one or two short sentences",
                    "one short sentence when it will do", "one short sentence, always"),
              _pole("thorough", "Thorough", "up to four sentences, with a detail or a reason",
                    "four or five sentences, with detail and reasons", "five to seven sentences, with detail and "
                                                                      "examples",
                    "as much detail as the question deserves, still spoken, with no lists"),
              "How long its answers are.", reviewed=True),
    Dimension("pace", "Voice", "Pace", _pole("slower", "Slower", ""), _pole("faster", "Faster", ""),
              "How fast it speaks.", voice=True, noticed=0.25, reviewed=True),
    Dimension("volume", "Voice", "Volume", _pole("quieter", "Quieter", ""), _pole("louder", "Louder", ""),
              "How loud it speaks.", voice=True, noticed=0.0),
)
BY_ID = {dimension.id: dimension for dimension in DIMENSIONS}
GROUPS = tuple(dict.fromkeys(dimension.group for dimension in DIMENSIONS))
POLES: dict[str, tuple[Dimension, int]] = {}
for _dimension in DIMENSIONS:
    POLES[_dimension.low.word] = (_dimension, -1)
    POLES[_dimension.high.word] = (_dimension, 1)
WORDS = tuple(POLES)
# What the brain or the review might call an end instead of its word.
ALIASES = {"casual": "informal", "relaxed": "informal", "shorter": "brief", "short": "brief", "concise": "brief",
           "longer": "thorough", "detailed": "thorough", "funnier": "playful", "funny": "playful", "quicker": "faster",
           "fast": "faster", "quick": "faster", "slow": "slower", "loud": "louder", "quiet": "quieter",
           "softer": "quieter", "nicer": "polite", "gentler": "polite", "blunter": "bold", "direct": "bold",
           "bolder": "bold", "honest": "candid", "simpler": "plain", "warmer": "warm", "colder": "reserved",
           "calmer": "calm", "livelier": "lively", "enthusiastic": "lively", "creative": "imaginative",
           "practical": "grounded", "swear": "salty", "swearing": "salty", "cleaner": "clean", "stricter": "formal"}

REACH = {1: "a little toward", 2: "toward", 3: "well toward", 4: "all the way to"}
COUNT = {1: "A notch", 2: "Two notches", 3: "Three notches", 4: "Four notches"}
ACCENTS = {"a": "American", "b": "British"}  # the built-in voices' first letter
GENDERS = {"f": "Female", "m": "Male"}  # and their second
DESIGNED_ACCENTS = ("Australian", "Irish", "Scottish", "Indian", "South African", "New Zealand", "Canadian",
                    "Southern US")
_SWEARING = re.compile(r"\b(?:swear(?:s|ing|words?)?|curse[sd]?|cursing|cuss(?:es|ed|ing)?|profan\w*|expletives?|"
                       r"f-?bombs?|obscen\w*|(?:bad|foul|strong|crude|coarse) language)\b")
_NOT = re.compile(r"\b(?:never|no|not|don't|dont|do not|stop|avoid|without|quit|refrain)\b")


# Values -------------------------------------------------------------------------------------------------------------
def quantize(value: object) -> float:
    """``value`` as the nearest notch, from -1 to 1. Raises ValueError for anything that isn't a number."""
    if isinstance(value, bool):
        raise ValueError("a setting is a number from -1 to 1")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("a setting is a number from -1 to 1") from None
    if not math.isfinite(number):
        raise ValueError("a setting is a number from -1 to 1")
    return max(-1.0, min(1.0, round(number / NOTCH) * NOTCH)) + 0.0


def neutral() -> dict[str, float]:
    return {dimension.id: 0.0 for dimension in DIMENSIONS}


def clean(values: Mapping[str, object] | None) -> dict[str, float]:
    """Every dimension, from ``values`` where it has a number and 0 where it doesn't; unknown names are left out."""
    found = neutral()
    for key, value in (values or {}).items():
        if key in found:
            try:
                found[key] = quantize(value)
            except ValueError:
                continue
    return found


def combine(*layers: Mapping[str, float] | None) -> dict[str, float]:
    """The layers added up, dimension by dimension: where the owner put a slider, then what Grow learned."""
    total = neutral()
    for layer in layers:
        for key, value in (layer or {}).items():
            if key in total:
                total[key] += float(value)
    return {key: quantize(value) for key, value in total.items()}


def toward(word: str) -> tuple[Dimension, int]:
    """The dimension one of its ends belongs to, and which end (-1 or 1). Raises ValueError naming the ends."""
    key = " ".join(str(word).lower().replace("_", " ").split())
    key = ALIASES.get(key, key)
    if key not in POLES:
        raise ValueError(f"there's no {word!r}; the ways to go are: {', '.join(WORDS)}")
    return POLES[key]


def notches(value: float) -> int:
    return round(abs(float(value)) / NOTCH)


def describe(dimension: Dimension, value: float) -> str:
    """Where a value sits, in words: "the middle", "a notch toward Informal", "two notches toward Brief"."""
    count = notches(value)
    if not count:
        return "the middle"
    return f"{COUNT[count].lower()} toward {dimension.pole(value).label}"


# The words ----------------------------------------------------------------------------------------------------------
def lines(values: Mapping[str, float], *, swearing: bool = True) -> list[str]:
    """What the sliders away from the middle ask of the brain's words, strongest first. The voice's own sliders
    (pace, volume) aren't here: the voice carries them. ``swearing`` False leaves out any swearing (a rule said not
    to)."""
    shown: list[tuple[int, int, str]] = []
    for index, dimension in enumerate(DIMENSIONS):
        value = float(values.get(dimension.id, 0.0))
        count = notches(value)
        if dimension.voice or not count:
            continue
        if dimension.id == "swearing" and value > 0 and not swearing:
            continue
        pole = dimension.pole(value)
        means = pole.means[min(count, len(pole.means)) - 1]
        line = f"{dimension.title}: {REACH[count]} {pole.label} ({means})"
        if dimension.id == "swearing" and value > 0:
            line += "; never at the owner, and never slurs or insults"
        shown.append((-count, index, line + "."))
    return [line for _, _, line in sorted(shown)]


def forbids_swearing(rules: Iterable[str]) -> bool:
    """Whether one of the owner's rules says not to swear ("never swear", "no profanity", "don't curse")."""
    for rule in rules:
        text = str(rule).lower()
        if _SWEARING.search(text) and _NOT.search(text):
            return True
    return False


def review_dials() -> str:
    """The dials the daily review may move, for its prompt: "length (-1 brief, 1 thorough), ..."."""
    return ", ".join(f"{dimension.id} (-1 {dimension.low.word}, 1 {dimension.high.word})"
                     for dimension in DIMENSIONS if dimension.reviewed)


# The voice ----------------------------------------------------------------------------------------------------------
def speed_factor(values: Mapping[str, float]) -> float:
    """How the pace slider changes the persona's speaking speed: 1 in the middle, about 9% a notch, 0.71 to 1.41."""
    return 2 ** (0.5 * float(values.get("pace", 0.0)))


def gain(values: Mapping[str, float]) -> float:
    """How the volume slider changes the loudness: 1 in the middle, down to -12 dB and up to +6 dB."""
    volume = float(values.get("volume", 0.0))
    decibels = 6.0 * volume if volume > 0 else 12.0 * volume
    return 10 ** (decibels / 20)


def louder(wav: bytes, factor: float) -> bytes:
    """A 16-bit WAV ``factor`` times as loud, never clipping: louder stops short of the loudest sample's limit. Anything
    that isn't a 16-bit WAV comes back unchanged."""
    if abs(factor - 1.0) < 1e-3 or not wav:
        return wav
    try:
        import numpy as np

        with wave.open(io.BytesIO(wav)) as clip:
            params = clip.getparams()
            frames = clip.readframes(clip.getnframes())
        if params.sampwidth != 2 or not frames:
            return wav
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32)
        peak = float(np.max(np.abs(samples))) if samples.size else 0.0
        scale = factor
        if factor > 1.0 and peak > 0:
            scale = min(factor, 0.97 * 32767 / peak)
        out = np.clip(np.round(samples * scale), -32768, 32767).astype("<i2")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as written:
            written.setparams(params)
            written.writeframes(out.tobytes())
        return buffer.getvalue()
    except (wave.Error, EOFError, ValueError, ImportError) as exc:
        log.debug("Couldn't change the loudness of a sentence: %s", exc)
        return wav


def voice_choices(voices: Iterable[str]) -> list[dict[str, str]]:
    """The built-in voices with the accent and voice their names stand for, for the Personas tab's filters."""
    found = []
    for name in voices:
        accent, gender = ACCENTS.get(name[:1]), GENDERS.get(name[1:2])
        if accent and gender and name[2:3] == "_":
            found.append({"name": name, "accent": accent, "gender": gender})
    return found


def describe_voice(accent: str, gender: str, values: Mapping[str, float]) -> str:
    """A description for VoiceDesign: the accent and voice asked for, colored by the persona's warmth and energy."""
    accents = {name.lower(): name for name in (*ACCENTS.values(), *DESIGNED_ACCENTS)}
    genders = {name.lower(): name for name in GENDERS.values()}
    chosen, voice = accents.get(" ".join(accent.lower().split())), genders.get(gender.strip().lower())
    if chosen is None:
        raise ValueError(f"pick one of these accents: {', '.join(accents.values())}")
    if voice is None:
        raise ValueError("the voice is female or male")
    words = []
    warmth, energy = float(values.get("warmth", 0.0)), float(values.get("energy", 0.0))
    if warmth >= 0.5:
        words.append("warm and friendly")
    elif warmth <= -0.5:
        words.append("cool and even")
    if energy >= 0.5:
        words.append("lively and bright")
    elif energy <= -0.5:
        words.append("calm and unhurried")
    described = f"A {voice.lower()} voice with a natural {chosen} accent"
    return described + (", " + ", ".join(words) if words else "") + ", speaking clearly."
