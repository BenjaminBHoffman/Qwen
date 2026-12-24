"""The action log: an append-only record of every change the assistant makes (FR-I2).

Why: the owner must be able to see what was done, when, from which device, and by which capability, both to trust
the automation and to undo mistakes. ``assistant log`` reads this file, and the learning layer listens to it.

Guarantees:
- Each record is one JSON line written with a single ``write()`` under a lock, to a file opened for appending.
  Writers in this process never interleave, and a crash loses at most the line being written; ``read()`` skips a
  damaged last line instead of failing.
- Every record carries its source: ``voice``, ``device:NAME``, ``review``, ``schedule``, or ``terminal`` (FR-D5).
  The source lives in a context variable. Python threads don't inherit context variables, so work handed to another
  thread must be wrapped with ``carry_context()``, or it would be logged as ``terminal`` (NFR-7.4).
- Listeners (such as the learning layer) are called after the record is on disk. A failing listener is logged and
  never breaks the log or the caller.

Security assumptions: details are written as given. Callers must never pass secrets or personal values (answers,
contact details, codes) here; record what happened, not the data it happened to.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("assistant_action_source", default="terminal")
_VALID_SOURCE = re.compile(r"^(?:voice|review|schedule|terminal|device:[\w .'()-]{1,64})$")


@dataclass(frozen=True)
class Record:
    ts: str
    source: str
    plugin: str
    action: str
    details: dict[str, Any] = field(default_factory=dict)


@contextmanager
def source(name: str) -> Iterator[None]:
    """Attribute every record made inside the block to ``name``, for example ``with source("device:iPhone"):``."""
    if not _VALID_SOURCE.match(name):
        raise ValueError(f"Unknown action-log source {name!r}; use voice, review, schedule, terminal, or device:NAME.")
    token = _SOURCE.set(name)
    try:
        yield
    finally:
        _SOURCE.reset(token)


def current_source() -> str:
    return _SOURCE.get()


def carry_context[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Wrap ``fn`` so that, run on another thread, it sees this thread's context variables.

    That carries the action-log source and every other context variable, such as the telemetry tag. Each call runs
    in its own copy of the captured context, so the wrapper is safe to call from several threads at once.
    """
    captured = contextvars.copy_context()

    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        return captured.copy().run(fn, *args, **kwargs)

    return run


class ActionLog:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._listeners: list[Callable[[Record], None]] = []

    def add_listener(self, listener: Callable[[Record], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def record(self, plugin: str, action: str, **details: Any) -> Record:
        """Append one record attributed to the current source, then tell the listeners."""
        entry = Record(
            ts=self._clock().isoformat(timespec="seconds"),
            source=current_source(),
            plugin=plugin,
            action=action,
            details=details,
        )
        line = json.dumps(asdict(entry), ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line)
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(entry)
            except Exception:
                log.exception("An action-log listener failed on %s.%s; the record itself was saved.", plugin, action)
        return entry

    def read(self, *, days: float | None = None, plugin: str | None = None, limit: int | None = None) -> list[Record]:
        """Records in time order, optionally only the last ``days`` days, one capability, or the last ``limit``."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        cutoff = self._clock() - timedelta(days=days) if days is not None else None
        records: list[Record] = []
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                entry = Record(raw["ts"], raw["source"], raw["plugin"], raw["action"], raw.get("details") or {})
            except (ValueError, KeyError, TypeError):
                log.warning("Skipping damaged line %d of %s.", number, self.path)
                continue
            if plugin is not None and entry.plugin != plugin:
                continue
            if cutoff is not None and datetime.fromisoformat(entry.ts) < cutoff:
                continue
            records.append(entry)
        return records[-limit:] if limit else records


def format_records(records: list[Record]) -> str:
    """One line per record, in local time, for ``assistant log``."""
    if not records:
        return "Nothing has been logged in that period."
    lines = []
    for entry in records:
        when = datetime.fromisoformat(entry.ts).astimezone().strftime("%Y-%m-%d %H:%M")
        detail = ", ".join(f"{key}={value}" for key, value in entry.details.items())
        lines.append(f"{when}  {entry.source:<16} {entry.plugin}.{entry.action}" + (f"  {detail}" if detail else ""))
    return "\n".join(lines)
