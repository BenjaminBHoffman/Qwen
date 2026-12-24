"""The background task queue (FR-B5, NFR-7.4).

Why: long work (a job run, an in-depth report) must not block the conversation. The assistant acknowledges it at
once, keeps talking, and reports when each task finishes, in the window and as a notification.

Guarantees:
- At most ``max_parallel`` tasks run at once (``tasks.max_parallel``, 2 by default); the rest wait their turn in the
  order they were asked for.
- A task whose name is already running or waiting is refused ("I'm already ..."), so a repeated request can't start
  the same work twice. Once it has finished, the same name can run again.
- Each task runs in the context it was submitted in: the action-log source (``voice``, ``device:iPhone``) and the
  telemetry tag travel with it, even when it starts later on another task's worker thread (NFR-7.4).
- A failing task never stops the runner. Running out of credit or hitting a plan limit says so plainly; any other
  error says the task failed, with the error (scrubbed of secrets) on screen. The next waiting task always starts.
- ``around``, when set (the voice server sets the lifecycle's ``work``), wraps each task's work, so Qwen is
  working while it runs, and heavy work waits for power when it must (Q-LIFE4).
- ``on_done`` is called once per task, outside the runner's lock; if it raises, that is logged and the queue carries
  on.

Security assumptions: task work is capability code, never model output; the runner only schedules it.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from .actionlog import carry_context
from .llm import PlanLimitReached
from .plugin import Reply, Task
from .redact import scrub

log = logging.getLogger(__name__)

State = Literal["queued", "running", "done", "failed"]


@dataclass(frozen=True)
class TaskStatus:
    name: str
    state: State
    submitted: datetime
    started: datetime | None = None
    finished: datetime | None = None
    result: Reply | None = None


@dataclass
class _Entry:
    name: str
    work: Callable[[], Reply | str]
    submitted: datetime
    state: State = "queued"
    started: datetime | None = None
    finished: datetime | None = None
    result: Reply | None = None

    def status(self) -> TaskStatus:
        return TaskStatus(self.name, self.state, self.submitted, self.started, self.finished, self.result)


class TaskRunner:
    def __init__(
        self,
        *,
        max_parallel: int = 2,
        on_done: Callable[[str, Reply], None] | None = None,
        keep_finished: int = 10,
        clock: Callable[[], datetime] | None = None,
        around: Callable[[str], AbstractContextManager[Any]] | None = None,
    ) -> None:
        if max_parallel < 1:
            raise ValueError("tasks.max_parallel must be at least 1.")
        self._max = max_parallel
        self._on_done = on_done
        self.around = around
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._cond = threading.Condition()
        self._running: list[_Entry] = []
        self._queue: deque[_Entry] = deque()
        self._finished: deque[_Entry] = deque(maxlen=keep_finished)
        self._reporting = 0

    def submit(self, task: Task) -> str:
        """Start or queue ``task``. Returns what to say: its acknowledgment, when it will start, or that it's on."""
        with self._cond:
            if any(entry.name == task.name for entry in (*self._running, *self._queue)):
                return f"I'm already {task.name}."
            entry = _Entry(task.name, carry_context(task.work), self._clock())
            if len(self._running) < self._max:
                self._start(entry)
                return task.ack
            waiting = [queued.name for queued in self._queue]
            running = [current.name for current in self._running]
            self._queue.append(entry)
        if waiting:
            return f"I'll start {task.name} after {_join(waiting, 'and')}."
        return f"I'll start {task.name} as soon as I finish {_join(running, 'or')}."

    def snapshot(self) -> tuple[list[TaskStatus], list[TaskStatus], list[TaskStatus]]:
        """Running, waiting, and recently finished tasks (newest first)."""
        with self._cond:
            return (
                [entry.status() for entry in self._running],
                [entry.status() for entry in self._queue],
                [entry.status() for entry in self._finished],
            )

    def describe(self) -> Reply:
        """The answer to "what are you working on?"."""
        running, waiting, finished = self.snapshot()
        lines = [f"- **Running:** {status.name}, since {_clock_time(status.started)}" for status in running]
        lines += [f"- **Waiting:** {status.name}" for status in waiting]
        for status in finished:
            label = "Finished" if status.state == "done" else "Failed"
            lines.append(f"- **{label}:** {status.name}: {status.result.say if status.result else ''}".rstrip(": "))
        show = "\n".join(lines)
        if not running and not waiting:
            return Reply("I'm not working on anything right now.", show)
        say = f"I'm {_join([status.name for status in running], 'and')}."
        if waiting:
            say += " One more task is waiting." if len(waiting) == 1 else f" {len(waiting)} more tasks are waiting."
        return Reply(say, show)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until nothing is running, waiting, or being reported. ``False`` if ``timeout`` passed first."""
        with self._cond:
            return self._cond.wait_for(lambda: not (self._running or self._queue or self._reporting), timeout)

    def _start(self, entry: _Entry) -> None:
        entry.state = "running"
        entry.started = self._clock()
        self._running.append(entry)
        threading.Thread(target=self._work, args=(entry,), name=f"task: {entry.name}", daemon=True).start()

    def _work(self, entry: _Entry) -> None:
        state: State
        try:
            with self.around(entry.name) if self.around is not None else nullcontext():
                outcome = entry.work()
            reply = outcome if isinstance(outcome, Reply) else Reply(str(outcome))
            state = "done"
        except PlanLimitReached as exc:
            said = f"I had to stop {entry.name}: the model account is out of credit or at a limit."
            reply = Reply(said, scrub(str(exc)))
            state = "failed"
        except Exception as exc:
            log.exception("The task %r failed", entry.name)
            reply = Reply(f"Something went wrong while {entry.name}.", scrub(str(exc)) or type(exc).__name__)
            state = "failed"
        with self._cond:
            entry.state, entry.finished, entry.result = state, self._clock(), reply
            self._running.remove(entry)
            self._finished.appendleft(entry)
            self._reporting += 1
            while self._queue and len(self._running) < self._max:
                self._start(self._queue.popleft())
        try:
            if self._on_done is not None:
                self._on_done(entry.name, reply)
        except Exception:
            log.exception("Reporting the end of the task %r failed", entry.name)
        finally:
            with self._cond:
                self._reporting -= 1
                self._cond.notify_all()


def _join(items: Sequence[str], word: str) -> str:
    if len(items) <= 2:
        return f" {word} ".join(items)
    return f"{', '.join(items[:-1])}, {word} {items[-1]}"


def _clock_time(moment: datetime | None) -> str:
    return moment.astimezone().strftime("%H:%M") if moment else ""
