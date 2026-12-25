"""Announcements: what Qwen tells you without being asked (a milestone done, a question, an approval needed).

The voice stream (voice/stream.py, from the old project) reads this feed: it says each event when nobody is talking
and reports back through ``heard`` (``pending``, ``spoken``, ``ack``). An event that asks something and isn't spoken
or acknowledged within ``notify_after`` seconds becomes a notice, which the Mac app posts as a notification.

Guarantees: ids only grow; the feed keeps the last 200 events; ``after(id)`` never returns an event twice to the
same reader; notices are handed out once each.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

ASKING = ("approval", "question")


@dataclass
class Event:
    id: int
    kind: str
    say: str
    show: str
    speak: bool = True
    where: str = ""
    target: str = ""
    follow_up: bool = False
    listen: float = 0.0
    at: float = 0.0
    state: str = "new"
    noticed: bool = False
    extra: dict[str, str] = field(default_factory=dict)


class EventFeed:
    notify_after = 20.0

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._events: deque[Event] = deque(maxlen=200)
        self._lock = threading.Lock()
        self._clock = clock
        self.last_id = 0
        self.listeners: list[Callable[[Event], None]] = []  # told of each event as it's added (the Chat tab's)

    def add(self, kind: str, say: str, show: str = "", *, target: str = "", speak: bool = True,
            follow_up: bool = False, listen: float = 0.0, **extra: str) -> Event:
        with self._lock:
            self.last_id += 1
            event = Event(self.last_id, kind, say.strip(), (show or say).strip(), speak, "", target, follow_up,
                          listen, self._clock(), extra=dict(extra))
            self._events.append(event)
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception:  # a listener never stops an announcement
                pass
        return event

    def after(self, event_id: int) -> list[Event]:
        with self._lock:
            return [event for event in self._events if event.id > event_id]

    def recent(self, limit: int = 20) -> list[Event]:
        with self._lock:
            return list(self._events)[-limit:]

    def heard(self, event_id: int, state: str, seconds: float = 0.0) -> None:
        with self._lock:
            for event in self._events:
                if event.id == event_id and state in ("pending", "spoken", "ack"):
                    if event.state != "ack":
                        event.state = state

    def notices(self) -> list[Event]:
        """Asking events nobody answered in time, each once: the app turns them into notifications."""
        now = self._clock()
        with self._lock:
            due = [event for event in self._events
                   if event.kind in ASKING and not event.noticed and event.state != "ack"
                   and now - event.at >= self.notify_after]
            for event in due:
                event.noticed = True
            return due
