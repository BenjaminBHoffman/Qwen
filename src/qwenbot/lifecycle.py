"""Presence: whether you're talking with Qwen (``awake``), it's idle (``dozing``), or it hasn't been used for a while
(``asleep``). Background work is separate: projects run in any state (the runner), and the orb shows both.

- Waking: the wake phrase, the orb, a typed message, or a paired device. Every turn counts as activity.
- After ``doze_after_minutes`` without activity: dozing. The brain unloads soon after (scheduler.py), which gives
  background work the memory; the speech engines stay loaded, so waking is quick.
- After ``sleep_after_minutes`` more: asleep. The speech engines unload too, and the conversation is forgotten.

Listeners hear every change (``on_change``); a failing listener is logged and never blocks the others.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

STATES = ("awake", "dozing", "asleep")


class Lifecycle:
    def __init__(self, settings: Callable[[], Any], *, clock: Callable[[], float] = time.monotonic,
                 state: str = "dozing") -> None:
        self._settings, self._clock = settings, clock
        self.state = state
        self._since = self._last = clock()
        self._listeners: list[Callable[[str], None]] = []
        self._lock = threading.Lock()

    def on_change(self, listener: Callable[[str], None]) -> None:
        self._listeners.append(listener)

    def wake(self) -> None:
        with self._lock:
            self._last = self._clock()
        self._set("awake")

    def touch(self) -> None:
        """Activity (a turn, a tap): stays awake, or wakes."""
        self.wake()

    def doze(self) -> None:
        self._set("dozing")

    def sleep(self) -> None:
        self._set("asleep")

    def tick(self) -> str:
        settings = self._settings().lifecycle
        now = self._clock()
        if self.state == "awake" and now - self._last >= settings.doze_after_minutes * 60:
            self._set("dozing")
        elif self.state == "dozing" and now - self._since >= settings.sleep_after_minutes * 60:
            self._set("asleep")
        return self.state

    def run(self, stop: threading.Event, every: float = 5.0) -> threading.Thread:
        def loop() -> None:
            while not stop.wait(every):
                self.tick()

        thread = threading.Thread(target=loop, name="lifecycle", daemon=True)
        thread.start()
        return thread

    def _set(self, state: str) -> None:
        with self._lock:
            if state == self.state:
                return
            self.state, self._since = state, self._clock()
        log.info("Qwen is %s.", state)
        for listener in list(self._listeners):
            try:
                listener(state)
            except Exception:
                log.exception("A lifecycle listener failed")
