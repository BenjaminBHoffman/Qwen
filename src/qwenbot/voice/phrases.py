"""Qwen's own quick lines (decision 33 in docs/DESIGN.md): said without asking the brain, when speed matters more than
the words. A greeting while the brain is still loading, a word while it wakes, a word while it looks something up.

Everything else Qwen says comes from the brain. These are varied (never the same line twice running), and personal:
the owner's first name now and then, and the time of day in a greeting.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime

# {n} is " Ben" ("Hey Ben"), {c} is ", Ben" ("Yes, Ben?"); either is "" when there's no name or by chance.
GREETINGS = ("Hey{n}! What do you need?", "Hi{n}! Right here.", "Yes{c}?", "Right here{c}.", "Hey{n}, go ahead.",
             "What can I do for you{c}?", "Hey! Go ahead.", "All ears{c}.", "Here{c}. What do you need?")
MORNING = ("Morning{n}! What do you need?", "Good morning{c}. What can I do?")
EVENING = ("Evening{n}! What can I do?", "Hey{n}, burning the midnight oil?")
# Never a stop phrase in Qwen's own lines (decision 53): heard back through the speakers, "one sec" stopped it.
WAKING = ("Just a moment{c}, waking up.", "Give me a moment, I was dozing.", "Coming{c}, just a moment.",
          "Hang on, warming up.")
LOOKING = ("Let me check.", "Just a moment, looking it up.", "Let me see.", "Checking now.", "Let me find out.",
           "Give me a second to look.")


class Phrases:
    def __init__(self, owner: Callable[[], str] = lambda: "", *, now: Callable[[], datetime] = datetime.now,
                 chance: random.Random | None = None) -> None:
        self._owner, self._now, self._chance = owner, now, chance or random.Random()
        self._last: dict[str, str] = {}

    def greeting(self) -> str:
        hour = self._now().hour
        pool = GREETINGS + (MORNING if 5 <= hour < 11 else EVENING if hour >= 21 or hour < 2 else ())
        return self._pick("greeting", pool)

    def waking(self) -> str:
        return self._pick("waking", WAKING)

    def looking(self) -> str:
        return self._pick("looking", LOOKING)

    def _pick(self, kind: str, pool: tuple[str, ...]) -> str:
        choices = [line for line in pool if line != self._last.get(kind)] or list(pool)
        line = self._chance.choice(choices)
        self._last[kind] = line
        name = " ".join(str(self._owner() or "").split()[:1])
        named = bool(name) and self._chance.random() < 0.5
        return line.format(n=f" {name}" if named else "", c=f", {name}" if named else "")
