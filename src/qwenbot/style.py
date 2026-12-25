"""How the owner likes Qwen to talk, learned over time (decision 36 in docs/DESIGN.md).

Four dials, each from -2 to +2, where 0 is the persona's own way: length (shorter to longer), formality (casual to
formal), humor (less to more), and pace (slower to quicker speech). They move a step at a time: when the owner says so
in any words ("shorter answers", "be funnier", "talk slower"), through the brain's adjust_style tool, and when the
daily review saw the day's turns show it (memory_review.py). The brain reads the dials on every turn, the pace sets
the voice's speed, and the Rules tab shows them and resets them.

Why this shape: assistants that keep a compact per-user steering state learned from feedback were preferred over
ones that don't, and people accept adaptation best as gradual learning they can see and undo (decision 36).
"""

from __future__ import annotations

import threading
from pathlib import Path

from .util.fsutil import read_json, write_json

DIALS = ("length", "formality", "humor", "pace")
SAID = {
    "length": {-2: "Keep answers very short: one sentence when it will do.", -1: "Keep answers shorter than usual.",
               1: "Answers can run a little longer, with more detail.", 2: "Give fuller answers, with detail."},
    "formality": {-2: "Be very casual and relaxed.", -1: "Be a bit more casual.", 1: "Be a bit more formal.",
                  2: "Be formal and polished."},
    "humor": {-2: "No jokes; keep it straight.", -1: "Joke less.", 1: "Bring a little more humor.",
              2: "Lots of humor and playful banter."},
    "pace": {-2: "Speak much slower.", -1: "Speak a little slower.", 1: "Speak a little quicker.",
             2: "Speak much quicker."},
}
PACE_STEP = 0.08  # how much each pace step changes the voice's speed


class Style:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def dials(self) -> dict[str, int]:
        data = read_json(self.path, {})
        dials = data.get("dials") if isinstance(data, dict) else None
        found = dials if isinstance(dials, dict) else {}
        return {dial: max(-2, min(2, int(found.get(dial) or 0))) for dial in DIALS}

    def adjust(self, dial: str, step: int) -> int:
        """Move ``dial`` a step (``step`` is +1 or -1); returns where it is now."""
        if dial not in DIALS:
            raise ValueError(f"The dials are {', '.join(DIALS)}, not {dial!r}.")
        with self._lock:
            dials = self.dials()
            dials[dial] = max(-2, min(2, dials[dial] + (1 if step > 0 else -1)))
            write_json(self.path, {"dials": dials})
        return dials[dial]

    def reset(self) -> None:
        with self._lock:
            write_json(self.path, {"dials": {dial: 0 for dial in DIALS}})

    def lines(self, *, with_pace: bool = True) -> list[str]:
        """The dials away from the middle, in words: for the brain (without the pace, which the voice carries) and
        for the Rules tab (with it)."""
        return [SAID[dial][value] for dial, value in self.dials().items()
                if value and (with_pace or dial != "pace")]

    def speed(self) -> float:
        """How the pace changes the persona's speaking speed: 1.0 at the middle."""
        return 1.0 + PACE_STEP * self.dials()["pace"]
