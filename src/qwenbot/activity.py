"""What Qwen is using right now, for the orb (decision 32 in docs/DESIGN.md).

The orb draws an orbiting structure for each of Qwen's capabilities: the built-in ones below, and one for every plugin
the owner adds. While a capability is in use, strands run from the orb's core to its structure. The summary the app
reads every second lists each capability with whether it's active: in use now, or used in the last few seconds, so a
lookup that took half a second still shows.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

BUILTIN = (("web", "Web search"), ("orchestration", "Orchestration"), ("coding", "Coding"), ("mac", "Your Mac"),
           ("memory", "Memory"))
LINGER = 3.0


class Activity:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, linger: float = LINGER) -> None:
        self._clock, self.linger = clock, linger
        self._lock = threading.Lock()
        self._busy: dict[str, int] = {}
        self._until: dict[str, float] = {}

    @contextmanager
    def using(self, capability: str) -> Iterator[None]:
        """Mark ``capability`` active while the block runs, and for a few seconds after."""
        with self._lock:
            self._busy[capability] = self._busy.get(capability, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._busy[capability] -= 1
                self._until[capability] = self._clock() + self.linger

    def pulse(self, capability: str, seconds: float | None = None) -> None:
        """Mark ``capability`` active for a moment: something quick, like saving a rule."""
        with self._lock:
            until = self._clock() + (self.linger if seconds is None else seconds)
            self._until[capability] = max(self._until.get(capability, 0.0), until)

    def active(self) -> set[str]:
        now = self._clock()
        with self._lock:
            return ({name for name, count in self._busy.items() if count > 0}
                    | {name for name, until in self._until.items() if until > now})

    def listing(self, plugins: list[tuple[str, str]] = ()) -> list[dict[str, object]]:
        """The capabilities for the summary, built-in first, then the plugins: id, name, and whether in use."""
        active = self.active()
        return [{"id": key, "name": name, "active": key in active} for key, name in (*BUILTIN, *plugins)]


@contextmanager
def using(activity: Activity | None, capability: str) -> Iterator[None]:
    """``activity.using(capability)``, or nothing when there's no tracker (tests, tools run alone)."""
    if activity is None:
        yield
        return
    with activity.using(capability):
        yield
