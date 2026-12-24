"""The Mac's Focus (Q-NOTE4): whether a Focus is on now, so announcements skip the speaking and go straight to a
notification.

Interface (checked December 22, 2026, against the scripts that read it and their users' reports; a live check in
docs/HANDOFF.md): macOS keeps its Focus state in ``~/Library/DoNotDisturb/DB``. ``Assertions.json`` holds
``data[0].storeAssertionRecords`` while a Focus is on because the owner turned it on, each record naming its mode in
``assertionDetails.assertionDetailsModeIdentifier``. ``ModeConfigurations.json`` holds ``data[0].modeConfigurations``,
each mode by its identifier with ``mode.name`` and ``triggers.triggers``; a time schedule there has
``enabledSetting`` 2 when it's on, and ``timePeriodStartTimeHour``, ``timePeriodStartTimeMinute``,
``timePeriodEndTimeHour``, and ``timePeriodEndTimeMinute``. Either key may be missing when nothing is set.

Known limits: the folder is protected, so reading it needs Full Disk Access for the program doing so (Terminal
usually has it; the voice server's Python needs it given); a Focus shared from another device, or turned on by place
or by app, isn't seen this way; and a schedule's days of the week aren't read, so a weekday-only schedule counts every
day. The Mac app (Q7) learns Focus from macOS itself instead.

Guarantees: ``focus_state`` never raises. It says on or off when the files say so, and unknown (``None``) with the
reason otherwise. ``FocusWatch`` reads at most every fifteen seconds and logs an unknown state's reason once.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FOLDER = Path.home() / "Library" / "DoNotDisturb" / "DB"
NO_ACCESS = ("macOS keeps the Focus state where only programs with Full Disk Access can read it; give the app running "
             "the voice server Full Disk Access in System Settings > Privacy & Security, or set announce.focus: false "
             "and let quiet hours decide")


@dataclass(frozen=True)
class FocusState:
    """``on`` is True or False when the Mac says so, and ``None`` when it can't be read (``why`` says why)."""

    on: bool | None
    name: str = ""
    why: str = ""


def focus_state(now: datetime | None = None, folder: Path | None = None,
                read: Callable[[Path], str] = lambda path: path.read_text(encoding="utf-8")) -> FocusState:
    """Whether a Focus is on at ``now`` (local time), turned on by hand or by its time schedule."""
    where = folder or FOLDER
    if not where.is_dir():
        return FocusState(None, why="this Mac doesn't keep a Focus state where Qwen can find it")
    try:
        assertions = _data(read(where / "Assertions.json"))
        configurations = _data(read(where / "ModeConfigurations.json"))
    except PermissionError:
        return FocusState(None, why=NO_ACCESS)
    except (OSError, ValueError):
        return FocusState(None, why="the Mac's Focus files couldn't be read as expected")
    modes = configurations.get("modeConfigurations") or {}
    records = assertions.get("storeAssertionRecords") or []
    if isinstance(records, list) and records:
        latest = max((record for record in records if isinstance(record, Mapping)),
                     key=lambda record: float(record.get("assertionStartDateTimestamp") or 0), default={})
        mode = str((latest.get("assertionDetails") or {}).get("assertionDetailsModeIdentifier") or "")
        return FocusState(True, _name(modes, mode))
    moment = (now or datetime.now().astimezone()).astimezone()
    minute = moment.hour * 60 + moment.minute
    for identifier, mode in _modes(modes):
        for trigger in ((mode.get("triggers") or {}).get("triggers") or []):
            span = _span(trigger)
            if span is not None and _within(minute, *span):
                return FocusState(True, _name(modes, identifier))
    return FocusState(False)


class FocusWatch:
    """``focus_state`` as announcements ask for it: on, off, or unknown, read at most every ``every`` seconds."""

    def __init__(self, read: Callable[[], FocusState] = focus_state, *, every: float = 15.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._read, self._every, self._clock = read, every, clock
        self._lock = threading.Lock()
        self._last: tuple[float, FocusState] | None = None
        self._told = ""

    def __call__(self) -> bool | None:
        with self._lock:
            now = self._clock()
            if self._last is None or now - self._last[0] >= self._every:
                self._last = (now, self._read())
            state = self._last[1]
            if state.on is None and state.why and state.why != self._told:
                self._told = state.why
                log.info("The Mac's Focus isn't known, so only quiet hours keep Qwen quiet: %s.", state.why)
        return state.on


def _data(text: str) -> Mapping[str, Any]:
    data = json.loads(text).get("data") or [{}]
    first = data[0] if isinstance(data, list) and data else {}
    return first if isinstance(first, Mapping) else {}


def _modes(modes: Any) -> Iterable[tuple[str, Mapping[str, Any]]]:
    if isinstance(modes, Mapping):
        return [(str(key), value) for key, value in modes.items() if isinstance(value, Mapping)]
    if isinstance(modes, list):
        return [(str((value.get("mode") or {}).get("modeIdentifier") or ""), value) for value in modes
                if isinstance(value, Mapping)]
    return []


def _name(modes: Any, identifier: str) -> str:
    for key, mode in _modes(modes):
        if key == identifier:
            return str((mode.get("mode") or {}).get("name") or "")
    return ""


def _span(trigger: Any) -> tuple[int, int] | None:
    if not isinstance(trigger, Mapping) or trigger.get("enabledSetting") != 2:
        return None
    try:
        start = int(trigger["timePeriodStartTimeHour"]) * 60 + int(trigger["timePeriodStartTimeMinute"])
        end = int(trigger["timePeriodEndTimeHour"]) * 60 + int(trigger["timePeriodEndTimeMinute"])
    except (KeyError, TypeError, ValueError):
        return None
    return start, end


def _within(minute: int, start: int, end: int) -> bool:
    if start < end:
        return start <= minute < end
    return start > end and (minute >= start or minute < end)
