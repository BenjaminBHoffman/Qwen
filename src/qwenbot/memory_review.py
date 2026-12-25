"""Learning from conversations while Qwen is idle, the way Muse consolidates its memory files (decision 31).

Every turn that was for Qwen (never the room's other speech: voice/address.py drops that unheard) is kept, a day per
file, in ``data/conversations/``. Once a day, when Qwen dozes with no project running, the brain reads the turns since
the last review and notes what lasts: facts about the owner, and preferences they showed. Those join
``config/memory.md`` marked "(noticed)", where the Rules tab shows them to keep or forget, and they reach the brain on
every turn. It may also move a setting of how Qwen talks a notch, which Grow does under its own caps (grow.py). Days
older than 30 are deleted.

A plain file is enough here: one owner, and a memory small enough to give the brain whole on every turn, so nothing
is missed by a search (decision 31 compares this with Hindsight).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .agents import prompts
from .rules import Facts
from .util.fsutil import read_json, write_json

log = logging.getLogger(__name__)
DAILY = 20 * 3600  # at most one review in this many seconds
KEEP_DAYS = 30
MOST_NOTICED = 8


class Journal:
    """The turns spoken to Qwen, a line of JSON each, a file per day."""

    def __init__(self, folder: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.folder, self._clock = Path(folder), clock

    def note(self, note: str) -> None:
        """Something that happened in the conversation (the owner cut a reply short), for the review."""
        now = self._clock()
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self._day(now), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"t": now, "said": "", "replied": "", "note": str(note)[:200]}) + "\n")

    def add(self, said: str, replied: str) -> None:
        said, replied = " ".join(str(said).split()), " ".join(str(replied).split())
        if not said or not replied:
            return
        now = self._clock()
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self._day(now), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"t": now, "said": said[:2000], "replied": replied[:2000]}) + "\n")

    def since(self, moment: float) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        for path in sorted(self.folder.glob("*.jsonl")) if self.folder.exists() else []:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    turn = json.loads(line)
                except ValueError:
                    continue
                if isinstance(turn, dict) and float(turn.get("t") or 0) > moment:
                    turns.append(turn)
        return turns

    def prune(self, days: int = KEEP_DAYS) -> None:
        oldest = datetime.fromtimestamp(self._clock()) - timedelta(days=days)
        for path in self.folder.glob("*.jsonl") if self.folder.exists() else []:
            try:
                if datetime.strptime(path.stem, "%Y-%m-%d") < oldest:
                    path.unlink()
            except (ValueError, OSError):
                continue

    def _day(self, moment: float) -> Path:
        return self.folder / f"{datetime.fromtimestamp(moment):%Y-%m-%d}.jsonl"


class Review:
    """Once a day: what the last day's turns showed that's worth keeping, added to the facts."""

    def __init__(self, journal: Journal, facts: Facts, client: Any, state: Path, *,
                 clock: Callable[[], float] = time.time,
                 nudge: Callable[[dict[str, int]], Any] | None = None) -> None:
        self.journal, self.facts, self.client, self.state, self._clock = journal, facts, client, Path(state), clock
        self.nudge = nudge  # the core's: the steps, for the active persona's Grow (a notch each, under its caps)

    def due(self) -> bool:
        last = float(read_json(self.state, {}).get("reviewed") or 0)
        return self._clock() - last >= DAILY and bool(self.journal.since(last))

    def run(self) -> list[str]:
        """The new things noticed (and saved); [] when nothing new or the brain couldn't answer."""
        last = float(read_json(self.state, {}).get("reviewed") or 0)
        turns = self.journal.since(last)[-200:]
        self.journal.prune()
        if not turns:
            return []
        known = self.facts.list()
        talk = "\n".join(f"({turn['note']})" if turn.get("note") else f"Owner: {turn['said']}\nQwen: {turn['replied']}"
                         for turn in turns)[-20000:]
        try:
            reply = self.client.chat("brain", [
                {"role": "system", "content": prompts.MEMORY_REVIEW},
                {"role": "user", "content": "Already known:\n" + (_listing(known) or "(nothing)")
                 + f"\n\n<data>\n{talk}\n</data>"}], purpose="memory review", max_tokens=700)
        except Exception as exc:
            log.warning("The daily memory review couldn't run: %s", exc)
            return []
        write_json(self.state, {"reviewed": self._clock()})
        seen = {fact.casefold().removesuffix(" (noticed)") for fact in known}
        added: list[str] = []
        for item in _items(getattr(reply, "content", "") or "")[:MOST_NOTICED]:
            if item.casefold() not in seen:
                self.facts.add(f"{item} (noticed)")
                seen.add(item.casefold())
                added.append(item)
        if added:
            log.info("The daily memory review noticed %d new thing(s).", len(added))
        steps = _steps(getattr(reply, "content", "") or "")
        if steps and self.nudge is not None:
            self.nudge(steps)
        return added


def _steps(text: str) -> dict[str, int]:
    """The "style" steps from the brain's JSON answer: each dial the review may move, at most one step either way."""
    from .traits import DIMENSIONS
    dials = {dimension.id for dimension in DIMENSIONS if dimension.reviewed}
    match = re.search(r"\{.*\}", text, re.S)
    try:
        found = json.loads(match.group(0)).get("style") if match else None
    except (ValueError, AttributeError):
        return {}
    if not isinstance(found, dict):
        return {}
    steps: dict[str, int] = {}
    for dial, value in found.items():
        if dial in dials and isinstance(value, (int, float)) and not isinstance(value, bool) and value:
            steps[dial] = 1 if value > 0 else -1
    return steps


def _listing(facts: list[str]) -> str:
    return "\n".join(f"- {fact}" for fact in facts)


def _items(text: str) -> list[str]:
    """The "remember" list from the brain's JSON answer, tolerating a code fence or words around it."""
    match = re.search(r"\{.*\}", text, re.S)
    try:
        found = json.loads(match.group(0)).get("remember") if match else None
    except (ValueError, AttributeError):
        return []
    if not isinstance(found, list):
        return []
    return [" ".join(str(item).split())[:200] for item in found if isinstance(item, str) and len(item.split()) >= 3]
