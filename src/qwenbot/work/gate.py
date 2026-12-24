"""The gate: Qwen works freely inside the workbench VM, and asks before anything that touches your Mac
(your choice: "VM by default, Mac with approval"; decision 7 in docs/DESIGN.md).

What asks:
- ``mac`` -- a command or file change on the Mac itself (through the Mac's NOCA sandbox).
- ``deliver`` -- copying a finished project out of the VM into a folder on the Mac.
With ``noca.mac_approval: once_per_project``, one yes covers that kind for the rest of the project; with
``each_time`` (the default) every request asks, showing the exact command or path.

Guarantees:
- ``ask`` blocks the project's worker (never the conversation) until you decide, or until ``stop`` is set (pause,
  cancel, shutdown), and it says what it's asking for aloud and in the app. A restart finds the same pending
  approval again instead of asking twice (store.request_approval).
- A yes is used once: the approval is consumed when the action runs, so a later identical request asks again.
- Decisions come only from you: the app's buttons, or the brain's tools acting on what you said. Text from the VM,
  web pages, or model output never decides.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .events import EventFeed
from .store import Approval, Store

log = logging.getLogger(__name__)


class Stopped(RuntimeError):
    """The project was paused, cancelled, or Qwen is shutting down."""


class Gate:
    def __init__(self, store: Store, events: EventFeed, mode: Callable[[], str]) -> None:
        self.store, self.events, self._mode = store, events, mode
        self._changed = threading.Condition()

    def ask(self, project_id: str, kind: str, title: str, detail: str, *, stop: threading.Event,
            spoken: str = "") -> bool:
        """True once you approve, False if you decline; raises ``Stopped`` if the project stops meanwhile."""
        if self._mode() == "once_per_project" and self.store.granted(project_id, kind):
            return True
        approval = self.store.request_approval(project_id, kind, title, detail)
        if approval.status == "approved":
            return True
        self.events.add("approval", spoken or f"I need your okay: {title}. Should I go ahead?",
                        f"{title}\n{detail}", target=approval.id, follow_up=True)
        log.info("Waiting for approval %s: %s", approval.id, title)
        with self._changed:
            while True:
                current = self.store.approval(approval.id)
                if current is not None and current.status in ("approved", "declined"):
                    return current.status == "approved"
                if stop.is_set():
                    raise Stopped("Stopped while waiting for your approval.")
                self._changed.wait(0.5)

    def done(self, project_id: str, kind: str, detail: str) -> None:
        """The approved action ran: its approval is used up (each_time mode asks again next time)."""
        if self._mode() == "once_per_project":
            return
        approval = self.store.request_approval(project_id, kind, "", detail)
        if approval.status == "approved":
            self.store.consume(approval.id)

    def decide(self, approval_id: str, approved: bool, *, by: str) -> bool:
        decided = self.store.decide(approval_id, approved, by=by)
        with self._changed:
            self._changed.notify_all()
        return decided

    def pending(self) -> list[Approval]:
        return self.store.pending_approvals()
