"""Running the queue (Q-TASK1, Q-TASK2, Q-TASK4; decision 139): each task planned, then run step by step from its
checkpoint, in the background.

Guarantees:
- At most ``tasks.max_parallel`` tasks run at once, the highest priority first; each runs inside ``around`` (the
  lifecycle's ``work``: Qwen is working, the Mac stays awake, heavy work waits for power).
- A task without a plan is planned first (``planner.py``); with no usable plan it fails, and the owner is told why.
- Each step runs the action its plan names, from the registry the conversation uses, so the same capability code,
  rules, and gatekeeper apply. Its result is stored before the checkpoint moves.
- A pause or cancel the owner asked for takes effect between steps; a running step is never killed.
- A step that asks for confirmation makes the task wait, with the question, until the owner answers; approving runs
  that step again and carries out its confirmation once, so nothing is done twice. (Q4c lets the gatekeeper answer
  most of these on its own.) A step that needs a conversation, or fails, fails the task with the reason, scrubbed.
- A step that starts long work (a capability's ``Task``) runs that work on the task's own thread.
- The owner hears each task's end once: done, failed, or waiting for them, announced as that kind (Q-NOTE1), so a
  task waiting for them can be approved from a notification. A one-step task (most scheduled ones) reports its
  step's own answer, as the kind its action names in ``kinds`` (a reminder); a scheduled run that was missed says it
  ran late, and when it was due.
- Tasks held for the end of a conversation (Q-CONV3) don't start while ``talking`` says the owner is in one, and
  ``schedule`` queues what's due before each round.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .gate import Declined, acting
from .llm import PlanLimitReached
from .planner import Plan
from .plugin import Action, Confirm, Dialog, Reply
from .plugin import Task as LongWork
from .redact import scrub
from .schedules import spoken
from .taskstore import TaskError, TaskRecord, TaskStore

log = logging.getLogger(__name__)
_SENTENCES = re.compile(r"[^.!?]+[.!?]")


@dataclass(frozen=True)
class Outcome:
    kind: str
    say: str = ""
    show: str = ""


class Executor:
    def __init__(self, store: TaskStore, actions: Callable[[], Mapping[str, Action]], *,
                 planner: Callable[[str], Plan | None], announce: Callable[..., None],
                 around: Callable[[str], AbstractContextManager[Any]] | None = None, max_parallel: int = 2,
                 repeatable: Callable[[str], bool] = lambda _action: False,
                 talking: Callable[[], bool] = lambda: False, schedule: Callable[[], Any] | None = None,
                 kinds: Mapping[str, str] | None = None) -> None:
        self._store = store
        self._actions = actions
        self._planner = planner
        self._announce = announce
        self._kinds = dict(kinds or {})
        self._around = around
        self._max = max_parallel
        self._repeatable = repeatable
        self._talking = talking
        self._schedule = schedule
        self._running: set[int] = set()
        self._lock = threading.Lock()

    def recover(self) -> list[TaskRecord]:
        """Take up what a crash or restart interrupted (``TaskStore.recover``), and say what needs the owner."""
        recovered = self._store.recover(self._repeatable)
        for record in recovered:
            if record.status == "waiting":
                self._waiting(record, f"{_first_up(record.title)} needs you.", record.question)
        return recovered

    def kick(self) -> list[threading.Thread]:
        """Start queued tasks while there's room; returns the threads started."""
        started = []
        with self._lock:
            while len(self._running) < self._max:
                record = self._store.next_queued(skip=tuple(self._running), deferred=not self._talking())
                if record is None:
                    break
                if not self._store.claim(record.id):
                    continue
                self._running.add(record.id)
                started.append(threading.Thread(target=self._work, args=(record.id,), name=f"task {record.id}",
                                                daemon=True))
        for thread in started:
            thread.start()
        return started

    def run(self, stop: threading.Event, interval: float = 2.0) -> None:
        """The voice server's executor thread: recover once, then start queued tasks every ``interval`` seconds."""
        self.recover()
        while not stop.is_set():
            try:
                if self._schedule is not None:
                    self._schedule()
                self.kick()
            except Exception:
                log.exception("Starting queued tasks failed; trying again in %g seconds.", interval)
            stop.wait(interval)

    def run_one(self, task_id: int) -> TaskRecord | None:
        """Run one queued task here and now (for Terminal commands and tests)."""
        if not self._store.claim(task_id):
            return self._store.get(task_id)
        with self._lock:
            self._running.add(task_id)
        self._work(task_id)
        return self._store.get(task_id)

    def _work(self, task_id: int) -> None:
        record = self._store.get(task_id)
        title = record.title if record else f"task {task_id}"
        try:
            with self._around(title) if self._around is not None else nullcontext():
                self._steps(task_id)
        except Exception as exc:
            log.exception("Task %s failed", task_id)
            self._end(task_id, "failed", f"Something went wrong while {title}.",
                      scrub(str(exc)) or type(exc).__name__)
        finally:
            with self._lock:
                self._running.discard(task_id)

    def _steps(self, task_id: int) -> None:
        while True:
            record = self._store.get(task_id)
            if record is None or record.status != "running":
                return
            if record.requested:
                paused = record.requested == "pause"
                self._store.move(task_id, "paused" if paused else "cancelled",
                                 say=None if paused else f"You cancelled {record.title}.")
                return
            if not record.planned:
                plan = self._planner(record.goal)
                if plan is None:
                    self._end(task_id, "failed", f"I couldn't turn \"{_short(record.goal)}\" into steps I can do.",
                              "Try saying it another way, or as smaller requests.")
                    return
                self._store.set_plan(task_id, plan.title, plan.steps, plan.missing)
                continue
            if record.checkpoint >= len(record.steps):
                self._done(record)
                return
            position = record.checkpoint
            action = self._actions().get(record.steps[position].action)
            if action is None:
                self._end(task_id, "failed", f"I can't do step {position + 1} of {record.title} any more.",
                          f"The action {record.steps[position].action} isn't loaded; is its capability turned off?")
                return
            self._store.start_step(task_id, position)
            outcome = self._run_step(action, record.steps[position].slots, approved=record.approved == position,
                                     where=f"{task_id}:{position}")
            if outcome.kind == "ask":
                waiting = self._store.hold_step(task_id, position, outcome.say)
                self._waiting(waiting, f"{_first_up(waiting.title)} needs you: {outcome.say}",
                              f"Say \"approve task {task_id}\" or \"cancel task {task_id}\".")
                return
            self._store.finish_step(task_id, position, ok=outcome.kind == "done", say=outcome.say, show=outcome.show)
            if outcome.kind == "declined":
                self._end(task_id, "cancelled", f"{outcome.say} I stopped {record.title} there.", "")
                return
            if outcome.kind != "done":
                self._end(task_id, "failed", f"I stopped {record.title} at step {position + 1}: {outcome.say}",
                          outcome.show)
                return

    def _run_step(self, action: Action, slots: Mapping[str, str], *, approved: bool, where: str = "") -> Outcome:
        try:
            with acting("plan", task=where, approved=approved):
                result: Any = action.run(slots)
                for _ in range(8):
                    if isinstance(result, LongWork):
                        result = result.work()
                    elif isinstance(result, Confirm):
                        if not approved:
                            return Outcome("ask", result.question.rstrip(" ?.") + "?")
                        result, approved = result.run(), False
                    else:
                        break
        except Declined as exc:
            return Outcome("declined", str(exc))
        except PlanLimitReached as exc:
            return Outcome("failed", "the model account is out of credit or at a limit.", scrub(str(exc)))
        except Exception as exc:
            log.exception("A step running %s failed", action.id)
            return Outcome("failed", f"{action.description.lower()} didn't work.",
                           scrub(str(exc)) or type(exc).__name__)
        if isinstance(result, Dialog):
            return Outcome("failed", "that step needs a conversation with you, so it can't run in the background.")
        replies = result if isinstance(result, list) else [result]
        said = [item if isinstance(item, Reply) else Reply(str(item)) for item in replies if item is not None]
        return Outcome("done", " ".join(reply.say for reply in said).strip() or "Done.",
                       "\n\n".join(reply.show for reply in said if reply.show).strip())

    def _done(self, record: TaskRecord) -> None:
        if len(record.steps) == 1 and not record.note:
            step = record.steps[0]
            self._end(record.id, "done", step.say, step.show, kind=self._kinds.get(step.action, "done"))
            return
        lines = [f"{index}. {step.say}" for index, step in enumerate(record.steps, start=1)]
        if record.note:
            lines.append(f"\nWhat I couldn't do: {record.note}")
        self._end(record.id, "done", f"I finished {record.title}.", "\n".join(lines))

    def _waiting(self, record: TaskRecord, say: str, show: str) -> None:
        """A task waits for the owner: announced as an approval of ``task N``, settled once it's no longer waiting."""
        store, task_id = self._store, record.id

        def settled() -> bool:
            now = store.get(task_id)
            return now is None or now.status != "waiting"

        self._tell(say, show, kind="approval", target=f"task {task_id}", settled=settled,
                   brief=f"{_first_up(record.title)} needs your approval; say approve task {task_id}, or cancel.")

    def _end(self, task_id: int, status: str, say: str, show: str, *, kind: str = "") -> None:
        record = self._store.get(task_id)
        if record is not None and record.late:
            say = f"{say} (I ran this late: it was due {spoken(datetime.fromisoformat(record.late))}.)"
        try:
            self._store.move(task_id, status, say=say, show=show)
        except TaskError:
            log.exception("Task %s couldn't be marked %s", task_id, status)
            return
        kind = kind or {"done": "done", "failed": "failed"}.get(status, "info")
        title = record.title if record is not None else f"task {task_id}"
        brief = (f"I finished {title}; it's on screen." if kind == "done" and len(_SENTENCES.findall(say)) > 1 else "")
        self._tell(say, show, kind=kind, brief=brief)

    def _tell(self, say: str, show: str, **details: Any) -> None:
        """Announce, and if that fails, log it: the task's own record already says how it ended."""
        try:
            self._announce(say, show, **details)
        except Exception:
            log.exception("Telling the owner about a task failed")


def _first_up(text: str) -> str:
    return text[:1].upper() + text[1:]


def _short(goal: str) -> str:
    words = " ".join(goal.split())
    return words if len(words) <= 60 else words[:57].rstrip() + "..."
