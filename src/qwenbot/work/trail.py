"""The workspace window's trail: what Qwen does in the workbench, as it does it (decision 43).

The coder works through NOCA's terminal service, which runs commands without drawing them on the workbench's desktop,
so the desktop alone looks idle while Qwen builds. The trail shows the work itself, beside the desktop: each command
the coder or the orchestrator runs (an acceptance check, a test run, an install) with its exit status and the end of
its output, each file written or edited, each checkpoint committed, and the project's announcements. Workspace calls
it (agents/workspace.py); housekeeping (folders made before a write, listings, diffs) is left out.

Like the Chat tab, it's held in memory only: the last ``LIMIT`` entries, gone when Qwen quits. ``version`` changes
with every entry, so the window asks only when there's something new.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

LIMIT = 300
SHOWN = 1500  # the end of a command's output that's kept


class Trail:
    def __init__(self, limit: int = LIMIT, *, clock: Callable[[], float] = time.time) -> None:
        self.limit = limit
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self._next = 1
        self.version = 0

    def add(self, kind: str, text: str, detail: str = "", ok: bool | None = None, project: str = "") -> None:
        """One thing done: a "command" (with ``ok`` and the end of its output in ``detail``), a "file", a "commit",
        or a "note"."""
        text = " ".join(str(text).split())[:600]
        if not text:
            return
        detail = str(detail).strip()
        with self._lock:
            self._entries.append({"id": self._next, "time": f"{datetime.fromtimestamp(self._clock()):%H:%M:%S}",
                                  "kind": kind, "text": text, "detail": detail[-SHOWN:], "ok": ok,
                                  "project": project})
            self._next += 1
            del self._entries[:-self.limit]
            self.version += 1

    def listing(self) -> dict[str, Any]:
        with self._lock:
            return {"version": self.version, "entries": [dict(entry) for entry in self._entries]}

    def recorder(self, project: str) -> Callable[..., None]:
        """What a project's workspace calls with each thing it does."""
        def record(kind: str, text: str, detail: str = "", ok: bool | None = None) -> None:
            self.add(kind, text, detail, ok, project)
        return record
