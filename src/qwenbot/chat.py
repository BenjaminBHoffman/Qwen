"""The Chat tab's transcript: what the owner said to Qwen and what Qwen said, as it's said (decision 41 in
docs/DESIGN.md).

For this session only. The transcript is held in memory, at most ``LIMIT`` messages (the oldest go first), and never
written anywhere, so it's gone when Qwen's core stops, as it does when the app quits. Clear empties it at once.

What's in it:
- The owner's turns that were for Qwen: a turn called by name, typed (the app's box, the phone, ``qwenbot say``), or a
  follow-up the brain answered. A follow-up it found wasn't for Qwen never appears, since the owner's words are added
  only once Qwen answers them (decision 28: speech that isn't for Qwen is dropped unseen).
- Qwen's answers, growing sentence by sentence as each is said.
- Its updates: a finished milestone, a question, an approval waiting, "I'm listening".
- A turn the owner went on with after it ended (decision 40) is one message: the first part is revised to the whole.

``version`` changes with every change, so the app asks for the transcript only when there's something new.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

LIMIT = 200
LONGEST = 4000  # characters in a message


class ChatLog:
    def __init__(self, limit: int = LIMIT, *, clock: Callable[[], float] = time.time) -> None:
        self.limit = limit
        self._clock = clock
        self._lock = threading.Lock()
        self._messages: list[dict[str, Any]] = []
        self._next = 1
        self.version = 0

    def add(self, who: str, text: str, kind: str = "spoken") -> int:
        """A new message from ``who`` ("you" or "qwen"); its id, or 0 when there were no words."""
        words = " ".join(str(text).split())
        if not words:
            return 0
        with self._lock:
            message = {"id": self._next, "who": who, "text": words[:LONGEST], "kind": kind,
                       "time": f"{datetime.fromtimestamp(self._clock()):%H:%M}"}
            self._next += 1
            self._messages.append(message)
            del self._messages[:-self.limit]
            self.version += 1
            return int(message["id"])

    def extend(self, message_id: int, text: str) -> None:
        """More of a message: the next sentence Qwen said."""
        words = " ".join(str(text).split())
        with self._lock:
            for message in self._messages:
                if message["id"] == message_id and words:
                    message["text"] = f"{message['text']} {words}"[:LONGEST]
                    self.version += 1
                    return

    def revise(self, message_id: int, text: str) -> bool:
        """A message said again in full: a turn the owner went on with. False when it's no longer kept."""
        words = " ".join(str(text).split())
        with self._lock:
            for message in self._messages:
                if message["id"] == message_id and words:
                    message["text"] = words[:LONGEST]
                    self.version += 1
                    return True
        return False

    def last(self, who: str) -> int:
        """The id of the latest message from ``who``, or 0."""
        with self._lock:
            return next((int(m["id"]) for m in reversed(self._messages) if m["who"] == who), 0)

    def clear(self) -> None:
        with self._lock:
            self._messages.clear()
            self.version += 1

    def listing(self) -> dict[str, Any]:
        """The transcript as the Chat tab reads it."""
        with self._lock:
            return {"version": self.version, "limit": self.limit,
                    "messages": [dict(message) for message in self._messages]}
