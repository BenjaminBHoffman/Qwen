"""Grow: a persona's settings learning from the owner, when its Grow toggle is on (decision 39 in docs/DESIGN.md).

Three ways a setting moves:
- Asked: "talk faster", "be bolder" (the brain's adjust_style tool). With Grow on it moves a notch at once and is
  kept; with Grow off it lasts for the conversation only (``session``). "From now on, ..." moves the slider itself,
  which the core does (personas.py), with Grow on or off.
- Noticed: cues in how the owner talks (``signals``): swearing, slang, laughing at a joke, cutting a reply short,
  asking "what?", how fast they speak. Cues only build up evidence, which fades with a half-life of three days. A
  setting moves a notch when the evidence is strong and spans at least two conversations (three for swearing), at
  most once a day for each setting and twice a day in all, and never further than its cap from where the owner put
  it (two notches; one for the pace; none for what Grow only learns by being asked).
- Reviewed: the daily review (memory_review.py) may move a setting a notch, under the same caps.

Every change is an entry with its reason in plain words ("A notch toward Informal: you swear now and then"); the
Personas tab lists them, and each can be undone. An undone change isn't learned again for 30 days. Keep makes the
changes the owner's own settings, Reset clears them, and moving a slider by hand clears what was learned for it.

Swearing is read two ways: for emphasis or delight, it counts toward Informal and, slowly, toward Salty; at Qwen or at
something broken, it's frustration, so Qwen gets briefer and calmer instead of looser. This follows communication
accommodation theory: converging on someone's way of talking reads as rapport, while overshooting reads as mimicry,
which is why noticing is slow and capped.

State is a JSON file per persona in ``data/grow/``, plus ``_owner.json`` for how fast the owner speaks. What the owner
said is never kept there: only scores, counts, and the reasons above. A damaged file is moved aside as
``NAME.json.broken``, kept rather than deleted, and Grow starts afresh for it, with a warning in the log: what it
learned can be learned again, but the core reads these files as it chooses the voice, and a core that won't start
can't talk.
"""

from __future__ import annotations

import logging
import re
import secrets
import statistics
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import traits
from .util.fsutil import StateFileError, read_json, write_json

log = logging.getLogger(__name__)

THRESHOLD = 3.0  # the evidence a noticed change needs
HALF_LIFE = 3 * 86400.0  # evidence fades by half in this many seconds
COOLDOWN = 20 * 3600.0  # at most one change a day for each setting
DAILY = 2  # and this many noticed or reviewed changes a day in all
CONVERSATIONS = 2  # the evidence has to come from this many conversations
SWEARING_CONVERSATIONS = 3
SUPPRESS = 30 * 86400.0  # an undone change isn't learned again for this long
GAP = 10 * 60.0  # a new conversation after this much quiet
FAST, SLOW = 190.0, 110.0  # words a minute: the owner talks fast, or slowly
RATES_KEPT, RATES_NEEDED = 12, 8
KEEP_INACTIVE = 40  # undone and kept changes listed, at most
SOURCES = ("asked", "noticed", "review", "before")

REASONS = {
    "swearing": "you swear now and then",
    "frustrated": "you sounded frustrated",
    "slang": "you talk casually",
    "formal": "you speak formally",
    "laughed": "you laughed at its jokes",
    "not_funny": "a joke fell flat",
    "cut_off": "you cut its answers short",
    "more": "you asked for more",
    "to_the_point": "you asked it to get to the point",
    "just_answer": "you wanted just the answer",
    "ideas": "you ask for its ideas",
    "plain": "you asked for plainer words",
    "technical": "you talk technically",
    "missed": "you asked it to say things again",
    "fast_talker": "you talk fast",
    "slow_talker": "you talk slowly",
    "excited": "you sound excited",
    "rude": "it came across as rude",
    "robotic": "it sounded robotic",
    "yes_man": "you wanted more pushback",
}


@dataclass(frozen=True)
class Signal:
    """A cue in one turn: toward one end of a dimension (``direction`` 1 is its right end), with a weight."""

    dimension: str
    direction: int
    weight: float
    reason: str


# What the cues are ------------------------------------------------------------------------------------------------
_WORD = re.compile(r"[a-z0-9']+")
PROFANE = frozenset({
    "fuck", "fucks", "fucking", "fuckin", "fucked", "fucker", "motherfucker", "motherfucking", "shit", "shits",
    "shitty", "shitting", "bullshit", "horseshit", "damn", "damned", "dammit", "damnit", "goddamn", "goddamnit", "ass",
    "asshole", "arse", "arsehole", "bitch", "bitching", "bastard", "crap", "crappy", "piss", "pissed", "bloody",
    "bugger", "bollocks", "wtf", "hell"})
CENSORED = re.compile(r"(?<![a-z])[a-z]\*{2,}[a-z]*")  # how some recognizers write a swear word: f***ing
NEGATIVE = frozenset({
    "wrong", "broken", "broke", "useless", "stupid", "idiot", "dumb", "terrible", "awful", "hate", "annoying", "worse",
    "worst", "again", "still", "ugh", "fail", "failed", "fails", "failing", "crashed", "crashing", "crashes", "bug",
    "bugs", "garbage", "rubbish", "sucks", "nonsense", "ridiculous", "slow", "stuck"})
NEGATIVE_PHRASES = ("doesn't work", "didn't work", "not working", "isn't working", "won't work", "why can't",
                    "why won't", "come on", "for god's sake", "what's wrong with you", "listen to me", "not what i",
                    "shut up")
SLANG = frozenset({"gonna", "wanna", "gotta", "kinda", "sorta", "dunno", "lemme", "gimme", "ya", "y'all", "yall",
                   "dude", "bro", "nah", "yep", "yup", "nope", "lol", "lmao", "omg", "tbh", "idk", "imo", "btw",
                   "ain't", "cuz", "sup", "yo", "gotcha", "cool beans"})
FORMAL = ("could you please", "would you please", "would you kindly", "could you kindly", "i would appreciate",
          "i'd appreciate it if", "thank you very much", "good morning", "good afternoon", "good evening",
          "kind regards", "if you would be so kind", "may i ask", "pardon me", "excuse me", "i would like",
          "would it be possible")
_LAUGH = re.compile(r"(?<![a-z])(?:(?:ha){2,}h?|he(?:he)+|lol|lmf?ao|rofl)(?![a-z])")
LAUGH_EMOJI = ("\U0001F602", "\U0001F923", "\U0001F606", "\U0001F639")
FUNNY = ("that's funny", "thats funny", "good one", "nice one", "you're funny", "youre funny", "hilarious",
         "made me laugh", "cracking me up", "cracked me up")
NOT_FUNNY = ("not funny", "stop joking", "no jokes", "enough jokes", "spare me the jokes", "cut the jokes",
             "less jokes", "fewer jokes")
MORE = ("tell me more", "go on", "keep going", "more detail", "more details", "elaborate", "say more", "go deeper",
        "and then what", "explain more", "expand on that", "dig deeper")
TO_THE_POINT = ("get to the point", "cut to the chase", "skip the pleasantries", "spit it out", "bottom line",
                "just tell me", "tl;dr", "tldr")
JUST_ANSWER = ("just answer", "just the answer", "i didn't ask", "i did not ask", "didn't ask for", "no suggestions",
               "stop suggesting", "just do it", "only answer")
IDEAS = ("any ideas", "what would you suggest", "what do you suggest", "any suggestions", "what would you do",
         "what do you think", "what do you recommend", "your thoughts", "what's your take", "whats your take")
PLAIN = ("in plain english", "in simple terms", "in plain words", "simpler words", "explain like i'm five",
         "explain it like i'm five", "eli5", "what does that mean", "what's that mean", "whats that mean",
         "i don't understand", "i dont understand", "too technical", "layman's terms", "laymans terms", "you lost me")
MISSED = ("come again", "say that again", "say again", "repeat that", "can you repeat", "could you repeat",
          "didn't catch that", "didnt catch that", "i missed that", "one more time")
MISSED_WORDS = frozenset({"what", "huh", "sorry", "pardon", "eh"})
EXCITED = ("awesome", "amazing", "let's go", "lets go", "woohoo", "woo hoo", "yay", "love it", "so excited",
           "fantastic", "incredible")
RUDE = ("that was rude", "that's rude", "thats rude", "don't be rude", "be nice", "be nicer", "a bit harsh",
        "too harsh", "so harsh", "no need to be rude", "watch your tone")
ROBOTIC = ("sound like a robot", "sounds like a robot", "so robotic", "too robotic", "sound robotic",
           "less robotic", "like a machine")
YES_MAN = ("you always agree", "stop agreeing", "yes-man", "yes man", "don't just agree", "dont just agree",
           "push back", "devil's advocate", "devils advocate", "be honest with me", "tell me if i'm wrong",
           "tell me if im wrong")
TECH = frozenset({
    "api", "apis", "json", "yaml", "regex", "sql", "database", "databases", "schema", "query", "queries", "server",
    "servers", "endpoint", "endpoints", "latency", "throughput", "kubernetes", "docker", "container", "containers",
    "python", "javascript", "typescript", "rust", "golang", "swift", "java", "kotlin", "compiler", "compile",
    "compiled", "function", "functions", "variable", "variables", "git", "commit", "commits", "merge", "rebase",
    "branch", "branches", "deploy", "deployment", "pipeline", "cpu", "gpu", "ram", "cache", "caching", "async",
    "await", "thread", "threads", "threading", "mutex", "kernel", "http", "https", "tcp", "udp", "dns", "ssl", "tls",
    "oauth", "jwt", "inference", "quantization", "quantized", "gguf", "llm", "llms", "embedding", "embeddings",
    "vector", "tensor", "tensors", "backend", "frontend", "framework", "frameworks", "library", "libraries",
    "dependency", "dependencies", "repo", "repository", "refactor", "refactoring", "pytest", "npm", "pip", "cli",
    "terminal", "shell", "bash", "zsh", "runtime", "heap", "pointer", "pointers", "struct", "enum", "protocol",
    "interface", "swiftui", "appkit", "xcode", "ide", "linux", "ubuntu", "macos", "vm", "sandbox", "websocket",
    "socket", "sockets", "payload", "serialization", "parser", "parsing", "algorithm", "algorithms", "recursion",
    "recursive", "linter", "lint", "generics", "closure", "closures", "lambda", "callback", "callbacks",
    "middleware", "microservice", "microservices", "bandwidth", "router", "firewall", "subnet", "ssh", "sudo",
    "chmod", "cron", "daemon", "launchd", "systemd", "nginx", "redis", "postgres", "sqlite", "kafka", "grpc",
    "graphql", "webhook", "webhooks", "sdk", "binary", "binaries", "linker", "bytecode", "wasm", "mlx", "onnx", "cuda",
    "coreml", "transformer", "transformers", "lora", "tokenizer"})
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
LEADING = frozenset({"hey", "hi", "ok", "okay", "so", "qwen"})  # how turns start, before what they say


def signals(text: str, *, typed: bool = False, after_reply: bool = False,
            names: Iterable[str] = ()) -> list[Signal]:
    """The cues in one turn the owner said (or typed) to Qwen. ``after_reply``: Qwen answered them a moment ago, so
    "what?" or a laugh is about that answer. ``names``: the persona's name, which isn't part of what was said."""
    raw = str(text)
    lowered = " ".join(raw.lower().replace("\u2019", "'").split())
    words = _WORD.findall(lowered)
    skip = LEADING | {name.lower() for name in names}
    while words and words[0] in skip:
        words = words[1:]
    if not words:
        return []

    def has(phrases: Iterable[str]) -> bool:
        return any(re.search(rf"(?<![a-z0-9']){re.escape(phrase)}(?![a-z0-9'])", lowered) for phrase in phrases)

    found: list[Signal] = []
    profane = any(word in PROFANE for word in words) or bool(CENSORED.search(lowered))
    frustrated = profane and (any(word in NEGATIVE for word in words) or has(NEGATIVE_PHRASES))
    if frustrated:
        found += [Signal("length", -1, 0.8, "frustrated"), Signal("energy", -1, 0.6, "frustrated"),
                  Signal("humor", -1, 0.5, "frustrated")]
    elif profane:
        found += [Signal("formality", 1, 1.0, "swearing"), Signal("swearing", 1, 0.6, "swearing")]
    casual = 0.3 * min(2, len({word for word in words if word in SLANG}))
    if typed and _EMOJI.search(raw):
        casual += 0.3
    if typed and len(words) >= 4 and raw == raw.lower() and any(c.isalpha() for c in raw):
        casual += 0.2
    if casual:
        found.append(Signal("formality", 1, round(casual, 2), "slang"))
    formal = sum(1 for phrase in FORMAL if has([phrase]))
    if formal:
        found.append(Signal("formality", -1, min(1.0, 0.5 * formal), "formal"))
    laughed = bool(_LAUGH.search(lowered)) or any(face in raw for face in LAUGH_EMOJI) or has(FUNNY)
    if has(NOT_FUNNY):
        found.append(Signal("humor", -1, 1.0, "not_funny"))
    elif laughed and not frustrated:
        found.append(Signal("humor", 1, 0.8 if after_reply else 0.3, "laughed"))
    if after_reply and has(MORE):
        found.append(Signal("length", 1, 0.8, "more"))
    if has(TO_THE_POINT):
        found += [Signal("politeness", 1, 0.7, "to_the_point"), Signal("length", -1, 0.5, "to_the_point")]
    if has(JUST_ANSWER):
        found += [Signal("initiative", -1, 0.8, "just_answer"), Signal("length", -1, 0.3, "just_answer")]
    elif has(IDEAS):
        found.append(Signal("initiative", 1, 0.5, "ideas"))
    if has(PLAIN):
        found.append(Signal("technicality", -1, 0.8, "plain"))
    else:
        technical = len({word for word in words if word in TECH})
        if technical >= 2:
            found.append(Signal("technicality", 1, 0.6 if technical >= 4 else 0.4, "technical"))
    missed = (len(words) <= 2 and words[-1] in MISSED_WORDS) or has(MISSED)
    if missed and after_reply and not typed:
        found.append(Signal("pace", -1, 0.8, "missed"))
    excited = sum(1 for phrase in EXCITED if has([phrase])) + (1 if typed and "!!" in raw else 0)
    if excited and not frustrated:
        found.append(Signal("energy", 1, min(0.6, 0.3 * excited), "excited"))
    if has(RUDE):
        found += [Signal("politeness", -1, 0.8, "rude"), Signal("warmth", 1, 0.4, "rude")]
    if has(ROBOTIC):
        found += [Signal("warmth", 1, 0.8, "robotic"), Signal("formality", 1, 0.4, "robotic")]
    if has(YES_MAN):
        found.append(Signal("candor", 1, 0.8, "yes_man"))
    return found


def words_per_minute(text: str, seconds: float | None) -> float | None:
    """How fast the owner spoke in one turn, from its words and its audio (which has about 0.7 s of quiet around the
    speech: the half second kept before it and the pause that ended it); None when the turn is too short to say."""
    if not seconds:
        return None
    count = len(_WORD.findall(str(text).lower()))
    speaking = float(seconds) - 0.7
    if count < 6 or speaking < 1.5:
        return None
    return count / speaking * 60.0


def change_text(change: Mapping[str, Any]) -> str:
    """A change in words: "A notch toward Informal: you swear now and then"."""
    dimension = traits.BY_ID[str(change["dimension"])]
    delta = float(change["delta"])
    count = max(1, min(4, traits.notches(delta)))
    return f"{traits.COUNT[count]} toward {dimension.pole(delta).label}: {change['reason']}"


def _when(moment: float) -> str:
    day = datetime.fromtimestamp(moment)
    return f"{day:%b} {day.day}"


# Learning ------------------------------------------------------------------------------------------------------------
class Grow:
    def __init__(self, folder: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.folder = Path(folder)
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, float]] = {}  # what Grow-off requests change for this conversation
        self._conversation = 0
        self._last_turn = -1e18

    # What's learned ---------------------------------------------------------------------------------------------
    def learned(self, slug: str) -> dict[str, float]:
        """What the persona's changes add up to, by dimension (0 where nothing was learned)."""
        total = traits.neutral()
        for change in self._active(self._load(slug)):
            total[change["dimension"]] += float(change["delta"])
        return total

    def session(self, slug: str) -> dict[str, float]:
        with self._lock:
            return dict(self._sessions.get(slug, {}))

    def changes(self, slug: str) -> list[dict[str, Any]]:
        """The persona's changes in force, newest first, as the Personas tab shows them."""
        listed = []
        for change in reversed(self._active(self._load(slug))):
            listed.append({"id": change["id"], "dimension": change["dimension"], "text": change_text(change),
                           "source": change["source"], "when": _when(float(change["at"]))})
        return listed

    def lines(self, slug: str) -> list[str]:
        """The changes in force, a line each, for the Rules tab's "How Qwen talks to you"."""
        return [f"{change['text']} ({change['when']})" for change in self.changes(slug)]

    def notes(self, slug: str) -> dict[str, str]:
        """For each slider Grow has moved, a line saying how far and why (and what holds for this conversation)."""
        state = self._load(slug)
        found: dict[str, str] = {}
        for dimension in traits.DIMENSIONS:
            parts = []
            mine = [change for change in self._active(state) if change["dimension"] == dimension.id]
            total = sum(float(change["delta"]) for change in mine)
            if traits.notches(total):
                why = next((change["reason"] for change in reversed(mine)
                            if (float(change["delta"]) > 0) == (total > 0)), "")
                parts.append(f"Grow moved it {traits.describe(dimension, total)}" + (f" ({why})" if why else ""))
            now = self.session(slug).get(dimension.id, 0.0)
            if traits.notches(now):
                parts.append(f"for this conversation, {traits.describe(dimension, now)}")
            if parts:
                text = "; ".join(parts)
                found[dimension.id] = text[:1].upper() + text[1:] + "."
        return found

    # Asked ------------------------------------------------------------------------------------------------------
    def ask(self, slug: str, dimension: str, direction: int, count: int, *, base: Mapping[str, float],
            keep: bool) -> tuple[str, float]:
        """The owner asked to go ``count`` notches toward one end. ``keep`` (Grow on): learned and kept; otherwise
        for this conversation only. Returns "kept", "for now", or "limit" (it's already at that end), and where the
        setting is now."""
        with self._lock:
            self._turn()  # so a request made in a conversation's first turn isn't taken for the last one's
            state = self._load(slug)
            now = self._effective(slug, state, base)[dimension]
            delta = traits.quantize(now + direction * count * traits.NOTCH) - now
            if not traits.notches(delta):
                return "limit", now
            if keep:
                self._add(state, dimension, delta, "asked", "you asked")
                self._save(slug, state)
            else:
                session = self._sessions.setdefault(slug, {})
                session[dimension] = session.get(dimension, 0.0) + delta
            return ("kept" if keep else "for now"), now + delta

    # Noticed ----------------------------------------------------------------------------------------------------
    def observe(self, slug: str, cues: Iterable[Signal], *, base: Mapping[str, float],
                skip: Iterable[str] = ()) -> list[dict[str, Any]]:
        """A turn's cues, added to the evidence; returns the changes they led to (usually none)."""
        cues = [cue for cue in cues if cue.dimension in traits.BY_ID and cue.dimension not in set(skip)]
        with self._lock:
            conversation, _ = self._turn()
            state = self._load(slug)
            now = self._clock()
            touched = []
            for cue in cues:
                if traits.BY_ID[cue.dimension].noticed <= 0:
                    continue
                evidence = state["evidence"].setdefault(cue.dimension, {"score": 0.0, "conversations": [],
                                                                         "reasons": {}, "at": now})
                score = float(evidence["score"]) * 0.5 ** (max(0.0, now - float(evidence["at"])) / HALF_LIFE)
                updated = score + cue.direction * cue.weight
                if score and (updated > 0) != (score > 0):  # the evidence turned around: start counting again
                    evidence["conversations"], evidence["reasons"] = [], {}
                evidence["score"], evidence["at"] = updated, now
                if (updated > 0) == (cue.direction > 0):
                    if conversation not in evidence["conversations"]:
                        evidence["conversations"] = (evidence["conversations"] + [conversation])[-6:]
                    evidence["reasons"][cue.reason] = float(evidence["reasons"].get(cue.reason, 0.0)) + cue.weight
                touched.append(cue.dimension)
            made = []
            for dimension in dict.fromkeys(touched):
                change = self._maybe_change(slug, state, dimension, base)
                if change is not None:
                    made.append(change)
            self._save(slug, state)
            return made

    def rate(self, words_a_minute: float | None) -> Signal | None:
        """How fast the owner spoke in a turn, kept with the last few; a cue when they usually talk fast or slowly."""
        if words_a_minute is None:
            return None
        with self._lock:
            path = self.folder / "_owner.json"
            owner = self._read(path)
            rates = [float(rate) for rate in owner.get("rates") or [] if isinstance(rate, (int, float))]
            rates = (rates + [round(float(words_a_minute), 1)])[-RATES_KEPT:]
            self.folder.mkdir(parents=True, exist_ok=True)
            write_json(path, {"rates": rates})
        if len(rates) < RATES_NEEDED:
            return None
        typical = statistics.median(rates)
        if typical > FAST:
            return Signal("pace", 1, 0.4, "fast_talker")
        if typical < SLOW:
            return Signal("pace", -1, 0.4, "slow_talker")
        return None

    def review(self, slug: str, steps: Mapping[str, int], *, base: Mapping[str, float]) -> list[dict[str, Any]]:
        """The daily review's steps (a dimension each, 1 or -1): a notch each, at most two, under Grow's caps."""
        made = []
        with self._lock:
            state = self._load(slug)
            for dimension, step in steps.items():
                if dimension in traits.BY_ID and traits.BY_ID[dimension].reviewed and step and len(made) < 2:
                    change = self._maybe_change(slug, state, dimension, base, direction=1 if step > 0 else -1,
                                                source="review", reason="the daily review noticed it")
                    if change is not None:
                        made.append(change)
            self._save(slug, state)
        return made

    def touch(self) -> bool:
        """A turn began: after ten quiet minutes it's a new conversation, and what Grow-off requests changed for the
        last one ends. True when that happened, so the voice is set again."""
        with self._lock:
            had = any(any(traits.notches(value) for value in session.values()) for session in self._sessions.values())
            _, fresh = self._turn()
            return had and fresh

    def end_conversation(self) -> bool:
        """The conversation is over: what Grow-off requests changed ends with it. True when there was any."""
        with self._lock:
            had = any(any(traits.notches(value) for value in session.values()) for session in self._sessions.values())
            self._sessions.clear()
            self._last_turn = -1e18
            return had

    # The owner's corrections ------------------------------------------------------------------------------------
    def undo(self, slug: str, change_id: str) -> dict[str, Any]:
        """Take one change back; what it learned isn't learned again for 30 days. Raises LookupError."""
        with self._lock:
            state = self._load(slug)
            for change in self._active(state):
                if change["id"] == change_id:
                    change["state"] = "undone"
                    direction = 1 if float(change["delta"]) > 0 else -1
                    state["suppressed"][change["dimension"]] = {"direction": direction,
                                                                "until": self._clock() + SUPPRESS}
                    state["evidence"].pop(change["dimension"], None)
                    self._save(slug, state)
                    return change
        raise LookupError("That change isn't in force any more; the Personas tab has the ones that are.")

    def keep(self, slug: str) -> dict[str, float]:
        """The changes in force become the owner's own: returns what to add to each slider, and clears them."""
        with self._lock:
            state = self._load(slug)
            added = traits.neutral()
            for change in self._active(state):
                added[change["dimension"]] += float(change["delta"])
                change["state"] = "kept"
            self._save(slug, state)
            return added

    def reset(self, slug: str) -> None:
        """Every change taken back, and this conversation's too; Grow can learn them again."""
        with self._lock:
            state = self._load(slug)
            for change in self._active(state):
                change["state"] = "undone"
            state["evidence"] = {}
            self._save(slug, state)
            self._sessions.pop(slug, None)

    def replace(self, slug: str, dimensions: Iterable[str]) -> None:
        """The owner moved these sliders by hand: what was learned for them gives way."""
        dimensions = set(dimensions)
        with self._lock:
            state = self._load(slug)
            for change in self._active(state):
                if change["dimension"] in dimensions:
                    change["state"] = "replaced"
            for dimension in dimensions:
                state["evidence"].pop(dimension, None)
                self._sessions.get(slug, {}).pop(dimension, None)
            self._save(slug, state)

    def forget(self, slug: str) -> None:
        """The persona was deleted."""
        with self._lock:
            (self.folder / f"{slug}.json").unlink(missing_ok=True)
            self._sessions.pop(slug, None)

    def migrate(self, slug: str, dials: Mapping[str, int]) -> list[dict[str, Any]]:
        """The four dials Qwen learned before this version (-2 to 2: length longer, formality more formal, humor more,
        pace quicker), as changes to this persona, so nothing learned is lost."""
        signs = {"length": ("length", 1), "formality": ("formality", -1), "humor": ("humor", 1), "pace": ("pace", 1)}
        made = []
        with self._lock:
            state = self._load(slug)
            for dial, value in dials.items():
                if dial in signs and isinstance(value, int) and value:
                    dimension, sign = signs[dial]
                    delta = traits.quantize(sign * max(-2, min(2, value)) * 0.5)
                    made.append(self._add(state, dimension, delta, "before", "learned before this version"))
            self._save(slug, state)
        return made

    # Inside -----------------------------------------------------------------------------------------------------
    def _turn(self) -> tuple[int, bool]:
        """The conversation this moment belongs to, and whether it just began."""
        now = self._clock()
        fresh = now - self._last_turn > GAP
        if fresh:
            self._conversation = int(now)
            self._sessions.clear()  # a request for "this conversation" ends with it
        self._last_turn = now
        return self._conversation, fresh

    def _maybe_change(self, slug: str, state: dict[str, Any], dimension: str, base: Mapping[str, float], *,
                      direction: int | None = None, source: str = "noticed",
                      reason: str = "") -> dict[str, Any] | None:
        now = self._clock()
        evidence = state["evidence"].get(dimension) or {}
        if direction is None:  # noticed: only once the evidence is strong, and from enough conversations
            score = float(evidence.get("score") or 0.0)
            needed = SWEARING_CONVERSATIONS if dimension == "swearing" else CONVERSATIONS
            if abs(score) < THRESHOLD or len(evidence.get("conversations") or []) < needed:
                return None
            direction = 1 if score > 0 else -1
            reasons = evidence.get("reasons") or {}
            reason = REASONS.get(max(reasons, key=reasons.get), "") if reasons else ""
        if now - float(state["nudged"].get(dimension, -1e18)) < COOLDOWN:
            return None
        today = f"{datetime.fromtimestamp(now):%Y-%m-%d}"
        if state["today"].get("date") != today:
            state["today"] = {"date": today, "count": 0}
        if int(state["today"].get("count") or 0) >= DAILY:
            return None
        held = state["suppressed"].get(dimension)
        if held and int(held.get("direction") or 0) == direction and now < float(held.get("until") or 0):
            return None
        learned = sum(float(change["delta"]) for change in self._active(state)
                      if change["dimension"] == dimension and change["source"] in ("noticed", "review"))
        if abs(learned + direction * traits.NOTCH) > traits.BY_ID[dimension].noticed + 1e-9:
            return None  # as far as noticing may move it from where the owner put it
        current = self._effective(slug, state, base)[dimension]
        if not traits.notches(traits.quantize(current + direction * traits.NOTCH) - current):
            return None  # already at that end
        change = self._add(state, dimension, direction * traits.NOTCH, source, reason or "Grow noticed it")
        state["evidence"].pop(dimension, None)
        state["nudged"][dimension] = now
        state["today"]["count"] = int(state["today"].get("count") or 0) + 1
        log.info("Grow moved %s's %s a notch toward %s (%s).", slug, dimension,
                 traits.BY_ID[dimension].pole(direction).label, change["reason"])
        return change

    def _add(self, state: dict[str, Any], dimension: str, delta: float, source: str, reason: str) -> dict[str, Any]:
        change = {"id": secrets.token_hex(4), "dimension": dimension, "delta": delta, "source": source,
                  "reason": reason, "at": self._clock(), "state": "active"}
        state["changes"].append(change)
        return change

    def _effective(self, slug: str, state: dict[str, Any], base: Mapping[str, float]) -> dict[str, float]:
        learned = traits.neutral()
        for change in self._active(state):
            learned[change["dimension"]] += float(change["delta"])
        return traits.combine(base, learned, self._sessions.get(slug))

    @staticmethod
    def _active(state: dict[str, Any]) -> list[dict[str, Any]]:
        return [change for change in state["changes"] if change.get("state") == "active"]

    def _read(self, path: Path) -> dict[str, Any]:
        try:
            raw = read_json(path, {})
        except StateFileError as exc:
            aside = path.with_name(path.name + ".broken")
            try:
                path.replace(aside)
            except OSError:
                pass
            log.warning("%s Grow kept it as %s and starts afresh for it.", exc, aside.name)
            raw = {}
        return raw if isinstance(raw, dict) else {}

    def _load(self, slug: str) -> dict[str, Any]:
        raw = self._read(self.folder / f"{slug}.json")
        changes = [change for change in raw.get("changes") or [] if isinstance(change, dict)
                   and change.get("dimension") in traits.BY_ID and isinstance(change.get("delta"), (int, float))
                   and change.get("id") and change.get("source") in SOURCES]
        return {"changes": changes, "evidence": dict(raw.get("evidence") or {}),
                "nudged": dict(raw.get("nudged") or {}), "today": dict(raw.get("today") or {}),
                "suppressed": dict(raw.get("suppressed") or {})}

    def _save(self, slug: str, state: dict[str, Any]) -> None:
        active = self._active(state)
        inactive = [change for change in state["changes"] if change.get("state") != "active"][-KEEP_INACTIVE:]
        state["changes"] = sorted(active + inactive, key=lambda change: float(change["at"]))
        self.folder.mkdir(parents=True, exist_ok=True)
        write_json(self.folder / f"{slug}.json", state)
