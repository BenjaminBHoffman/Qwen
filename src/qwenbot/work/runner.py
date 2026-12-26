"""The background runner: one project at a time (the models can't share the Mac's memory any finer), on its own
thread, never on the conversation's.

Guarantees:
- Projects run in priority, then arrival, order; a paused or waiting project is skipped until resumed or answered.
- Pausing or cancelling sets the running project's stop flag; every model call, tool, and approval wait checks it.
- A crash or restart loses nothing: the next start resumes the project at its last checkpoint (store.py).
- Project work rests only when the battery runs low (decision 63): on battery below
  ``lifecycle.battery_floor_percent`` (20), no project starts, and a running one is paused at its next step (checked
  every minute); it picks up where it was once the Mac is charging or back above the floor. Work holds a power
  assertion so the Mac doesn't idle-sleep mid-project.
- An unexpected failure doesn't end the project: it waits, with the problem as its question, so the owner can say
  "try again" once it's fixed.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from ..activity import using
from ..models.client import ModelError
from .events import EventFeed
from .gate import Stopped
from .store import Project, Store

log = logging.getLogger(__name__)

SKIP_WORDS = ("skip", "move on", "next one")
STOP_WORDS = ("stop the project", "cancel", "give up", "stop it", "abandon")


class Runner:
    def __init__(self, store: Store, events: EventFeed, orchestrator: Any,
                 workspace_for: Callable[[Project], Any], *,
                 low_battery: Callable[[], tuple[bool, int | None]] = lambda: (False, None),
                 floor: Callable[[], int] = lambda: 20, power: Any = None, gate: Any = None,
                 mac_workspace_for: Callable[[Project], Any] | None = None, power_check: float = 60.0) -> None:
        self.store, self.events, self.orchestrator = store, events, orchestrator
        self.workspace_for, self.gate, self.mac_workspace_for = workspace_for, gate, mac_workspace_for
        self._low_battery, self._floor, self._power = low_battery, floor, power
        self._power_check = power_check  # seconds between battery checks while a project runs
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._lock = threading.Lock()
        self._current: tuple[str, threading.Event] | None = None
        self._thread: threading.Thread | None = None
        self._battery_told = False

    # Control --------------------------------------------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="project-runner", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._quit.set()
        self._stop_current()
        self._wake.set()

    def queue(self, title: str, brief: str, *, coder: str = "", group: str = "") -> Project:
        project = self.store.create_project(title, brief, coder=coder, group=group)
        self.store.log(project.id, -1, "owner", "brief", f"Asked for: {title}", brief)
        self._wake.set()
        return project

    def pause(self, project_id: str) -> None:
        self.store.update(project_id, paused=True)
        self._stop_current(project_id)

    def resume(self, project_id: str) -> None:
        self.store.update(project_id, paused=False)
        self._wake.set()

    def cancel(self, project_id: str) -> None:
        self.store.update(project_id, status="cancelled", phase="Cancelled", finished=time.time())
        self._stop_current(project_id)

    def answer(self, project_id: str, text: str) -> str:
        """The owner's answer to a waiting project's question; returns what happens now, in a few words."""
        project = self.store.project(project_id)
        if project is None:
            return "I can't find that project."
        lowered = text.lower()
        if any(word in lowered for word in STOP_WORDS):
            self.cancel(project_id)
            return "stopped"
        if project.status == "waiting" and any(word in lowered for word in SKIP_WORDS) and project.milestones:
            self.store.update_milestone(project_id, project.current, status="skipped")
            self.store.update(project_id, status="building", question="", answer="")
            self._wake.set()
            return "skipping that milestone"
        resume_to = "building" if project.milestones else ("planning" if project.design else "designing")
        self.store.update(project_id, status=resume_to if project.status == "waiting" else project.status,
                          question="", answer=text.strip()[:2000])
        self._wake.set()
        return "carrying on"

    def mac_command(self, project_id: str, command: str) -> None:
        """Run ``command`` on the Mac in the delivered project's folder, after the owner approves it (gate.py)."""
        project = self.store.project(project_id)
        if project is None or self.gate is None or self.mac_workspace_for is None:
            raise RuntimeError("Running things on the Mac isn't set up; run the installer's NOCA step again.")
        detail = f"In {project.delivered_to}: {command}"

        def work() -> None:
            try:
                if not self.gate.ask(project.id, "mac", f"run `{command[:80]}` on your Mac", detail,
                                     stop=self._quit):
                    self.events.add("progress", "Okay, I won't run it.", target=project.id, speak=False)
                    return
                with using(getattr(self, "activity", None), "mac"):
                    code, output = self.mac_workspace_for(project).run(command)
                self.gate.done(project.id, "mac", detail)
                self.store.log(project.id, -1, "mac", "run", f"$ {command[:160]} -> exit {code}", output[-4000:])
                tail = output.strip().splitlines()[-1][:200] if output.strip() else ""
                self.events.add("progress", f"It ran on your Mac and finished with exit code {code}."
                                + (f" The last line said: {tail}" if tail else ""), target=project.id)
            except Stopped:
                return
            except Exception as exc:
                log.exception("A Mac command failed")
                self.events.add("progress", f"Running it on your Mac failed: {exc}", target=project.id)

        threading.Thread(target=work, name="mac-command", daemon=True).start()

    @property
    def current(self) -> str | None:
        with self._lock:
            return self._current[0] if self._current else None

    # The loop -------------------------------------------------------------------------------------------------------
    def _loop(self) -> None:
        while not self._quit.is_set():
            self._wake.wait(5.0)
            self._wake.clear()
            if self._quit.is_set():
                return
            project = self.store.next_runnable()
            if project is None:
                continue
            low, charge = self._battery()
            if low:
                if not self._battery_told:
                    self.events.add("progress", f"Project work is resting: the battery is at {_charge(charge)}. I'll "
                                                f"carry on once the Mac is charging or above {self._floor()}%.",
                                    target=project.id, speak=False)
                    self._battery_told = True
                if project.status == "queued":
                    self.store.update(project.id, phase=f"Waiting: battery below {self._floor()}%")
                continue
            if self._battery_told:
                self.events.add("progress", f"Back to {project.title}: the battery's fine again.",
                                target=project.id, speak=False)
            self._battery_told = False
            self._run(project)

    def _battery(self) -> tuple[bool, int | None]:
        try:
            return self._low_battery()
        except Exception:
            log.exception("The battery couldn't be read; project work goes on")
            return False, None

    def _watch_battery(self, project: Project, stop: threading.Event, ended: threading.Event) -> None:
        """While ``project`` runs: once the battery is low, it's paused at its next step, to carry on later."""
        while not ended.wait(self._power_check):
            low, charge = self._battery()
            if low and not stop.is_set():
                self._battery_told = True
                self.events.add("progress", f"The battery is at {_charge(charge)}, so I've paused {project.title}; "
                                            "I'll pick it up where it was once the Mac is charging.",
                                target=project.id)
                log.info("Project %s rests: the battery is at %s.", project.slug, _charge(charge))
                stop.set()
                return

    def _run(self, project: Project) -> None:
        stop, ended = threading.Event(), threading.Event()
        with self._lock:
            self._current = (project.id, stop)
        if self._power is not None:
            self._power.start()
        threading.Thread(target=self._watch_battery, args=(project, stop, ended), name="project-battery",
                         daemon=True).start()
        try:
            workspace = self.workspace_for(project)
            outcome = self.orchestrator.run(project.id, workspace, stop=stop)
            log.info("Project %s: %s", project.slug, outcome)
        except Stopped:
            log.info("Project %s stopped.", project.slug)
        except Exception as exc:
            if not stop.is_set():
                self._problem(project, exc)
        finally:
            ended.set()
            if self._power is not None:
                self._power.stop()
            with self._lock:
                self._current = None
            self._wake.set()

    def _problem(self, project: Project, exc: Exception) -> None:
        log.exception("Project %s hit a problem", project.slug)
        reason = str(exc).strip() or exc.__class__.__name__
        if not isinstance(exc, ModelError | OSError | RuntimeError):
            reason = f"{exc.__class__.__name__}: {reason}"
        question = f"{project.title} hit a problem: {reason[:300]}. Should I try again?"
        self.store.update(project.id, status="waiting", question=question, error=reason[:500])
        self.store.log(project.id, project.current, "system", "problem", reason[:300])
        self.events.add("question", question, target=project.id, follow_up=True)

    def _stop_current(self, project_id: str | None = None) -> None:
        with self._lock:
            if self._current is not None and (project_id is None or self._current[0] == project_id):
                self._current[1].set()


def _charge(charge: int | None) -> str:
    return f"{charge}%" if charge is not None else "low"
