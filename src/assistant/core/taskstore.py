"""The persistent task queue (Q-TASK1, Q-TASK3, Q-TASK4; decision 139): goals, plans, steps, and checkpoints.

Why: work handed to Qwen has to survive a crash, a sleep, or a restart, and carry on from where it stopped. Each task
lives in SQLite in the home folder (``data/tasks.db``), with its goal (the owner's words), its plan, and the result of
every step, so any process on the Mac can read it and the voice server's executor runs it.

Guarantees:
- Every change is one transaction, so a crash leaves the last committed state, never half of one.
- A task's checkpoint is its next step: a step is marked started before it runs, and done (with its result) after;
  only finishing a step moves the checkpoint.
- ``recover`` (at start-up) puts tasks that were running back in the queue at their checkpoint. A step that had
  started but not finished runs again only if its action is repeatable; otherwise the task waits for the owner, who
  says whether to try it again: nothing is repeated on Qwen's own say-so.
- Status changes follow one table, so a finished or cancelled task can't start again by mistake (``TaskError``).
  Pausing or cancelling a running task is a request, and takes effect between steps.
- The queue runs the highest priority first, then the oldest.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ACTIVE = ("running", "waiting", "queued", "paused")
FINISHED = ("done", "failed", "cancelled")
MOVES: dict[str, set[str]] = {
    "queued": {"running", "paused", "cancelled"},
    "running": {"done", "failed", "waiting", "paused", "cancelled", "queued"},
    "paused": {"queued", "cancelled"},
    "waiting": {"queued", "cancelled"},
    "done": set(), "failed": set(), "cancelled": set(),
}
URGENT = 10
# Columns added after the table was first made (Q4b): an older tasks.db gains them when it's opened.
ADDED = (("late", "TEXT NOT NULL DEFAULT ''"), ("deferred", "INTEGER NOT NULL DEFAULT 0"))
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    planned INTEGER NOT NULL DEFAULT 0,
    checkpoint INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT -1,
    requested TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    late TEXT NOT NULL DEFAULT '',
    deferred INTEGER NOT NULL DEFAULT 0,
    say TEXT NOT NULL DEFAULT '',
    show TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    position INTEGER NOT NULL,
    action TEXT NOT NULL,
    slots TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    say TEXT NOT NULL DEFAULT '',
    show TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (task_id, position)
);
"""


class TaskError(RuntimeError):
    """A change the task's status doesn't allow; the message says why."""


@dataclass(frozen=True)
class Step:
    action: str
    slots: Mapping[str, str] = field(default_factory=dict)
    why: str = ""
    status: str = "pending"
    say: str = ""
    show: str = ""


@dataclass(frozen=True)
class TaskRecord:
    id: int
    title: str
    goal: str
    source: str
    status: str
    priority: int
    planned: bool
    checkpoint: int
    approved: int
    requested: str
    question: str
    note: str
    late: str
    deferred: bool
    say: str
    show: str
    created: str
    updated: str
    steps: tuple[Step, ...]

    @property
    def progress(self) -> str:
        if not self.planned:
            return "being planned"
        done = sum(step.status == "done" for step in self.steps)
        return f"{done} of {len(self.steps)} step{'s' if len(self.steps) != 1 else ''}"


class TaskStore:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)
            have = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            for name, kind in ADDED:
                if name not in have:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")

    # Adding and reading ----------------------------------------------------------------------------------------------
    def add(self, goal: str, *, title: str = "", steps: Sequence[Step] | None = None, source: str = "voice",
            priority: int = 0, late: str = "", deferred: bool = False) -> TaskRecord:
        """Queue a goal: already planned when ``steps`` are given, else the executor plans it first. ``late`` is when
        a missed scheduled run was due; ``deferred`` holds it until the conversation is over (Q-CONV3)."""
        now = self._now()
        with self._db() as db:
            cursor = db.execute(
                "INSERT INTO tasks (title, goal, source, status, priority, planned, late, deferred, created, updated) "
                "VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
                (title or _title(goal), goal, source, priority, int(steps is not None), late, int(deferred), now, now))
            task_id = int(cursor.lastrowid or 0)
            if steps:
                self._insert_steps(db, task_id, steps)
        return self._require(task_id)

    def set_plan(self, task_id: int, title: str, steps: Sequence[Step], note: str = "") -> TaskRecord:
        with self._db() as db:
            db.execute("DELETE FROM steps WHERE task_id = ?", (task_id,))
            self._insert_steps(db, task_id, steps)
            db.execute("UPDATE tasks SET title = ?, planned = 1, checkpoint = 0, note = ?, updated = ? WHERE id = ?",
                       (title, note, self._now(), task_id))
        return self._require(task_id)

    def get(self, task_id: int) -> TaskRecord | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._record(db, row) if row else None

    def tasks(self, statuses: Sequence[str] = (*ACTIVE, *FINISHED), *, limit: int = 50) -> list[TaskRecord]:
        """Active tasks first (running, waiting, queued, paused; by priority, then age), then the latest finished."""
        marks = ",".join("?" for _ in statuses)
        rank = " ".join(f"WHEN '{status}' THEN {index}" for index, status in enumerate((*ACTIVE, *FINISHED)))
        with self._db() as db:
            rows = db.execute(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY CASE status {rank} END, "
                              "CASE WHEN status IN ('done', 'failed', 'cancelled') THEN 0 ELSE priority END DESC, "
                              "CASE WHEN status IN ('done', 'failed', 'cancelled') THEN updated END DESC, id "
                              "LIMIT ?", (*statuses, limit)).fetchall()
            return [self._record(db, row) for row in rows]

    def next_queued(self, skip: Sequence[int] = (), *, deferred: bool = True) -> TaskRecord | None:
        """The next task to start; with ``deferred`` false, one held for the end of a conversation isn't one."""
        # "id NOT IN (NULL)" is never true in SQL, so with nothing to skip there's no such condition at all.
        unless = f" AND id NOT IN ({','.join('?' for _ in skip)})" if skip else ""
        unless += "" if deferred else " AND deferred = 0"
        with self._db() as db:
            row = db.execute(f"SELECT * FROM tasks WHERE status = 'queued'{unless} ORDER BY priority DESC, id LIMIT 1",
                             tuple(skip)).fetchone()
            return self._record(db, row) if row else None

    # Running --------------------------------------------------------------------------------------------------------
    def claim(self, task_id: int) -> bool:
        """Queued to running, for exactly one executor."""
        with self._db() as db:
            return db.execute("UPDATE tasks SET status = 'running', updated = ? WHERE id = ? AND status = 'queued'",
                              (self._now(), task_id)).rowcount == 1

    def start_step(self, task_id: int, position: int) -> None:
        with self._db() as db:
            db.execute("UPDATE steps SET status = 'started' WHERE task_id = ? AND position = ?", (task_id, position))

    def finish_step(self, task_id: int, position: int, *, ok: bool, say: str, show: str = "") -> None:
        """Record a step's result; a step that worked moves the checkpoint past it."""
        with self._db() as db:
            db.execute("UPDATE steps SET status = ?, say = ?, show = ? WHERE task_id = ? AND position = ?",
                       ("done" if ok else "failed", say, show, task_id, position))
            if ok:
                db.execute("UPDATE tasks SET checkpoint = ?, approved = -1, updated = ? WHERE id = ?",
                           (position + 1, self._now(), task_id))

    def hold_step(self, task_id: int, position: int, question: str) -> TaskRecord:
        """The step needs the owner: it goes back to pending, and the task waits with the question."""
        with self._db() as db:
            db.execute("UPDATE steps SET status = 'pending' WHERE task_id = ? AND position = ?", (task_id, position))
        return self.move(task_id, "waiting", question=question)

    def move(self, task_id: int, status: str, *, question: str = "", say: str | None = None,
             show: str | None = None) -> TaskRecord:
        with self._db() as db:
            current = self._status(db, task_id)
            if status not in MOVES[current]:
                raise TaskError(f"Task {task_id} is {current}, so it can't be {status}.")
            db.execute("UPDATE tasks SET status = ?, question = ?, requested = '', say = COALESCE(?, say), "
                       "show = COALESCE(?, show), updated = ? WHERE id = ?",
                       (status, question, say, show, self._now(), task_id))
        return self._require(task_id)

    # The owner's controls -------------------------------------------------------------------------------------------
    def pause(self, task_id: int) -> TaskRecord:
        return self._ask_for(task_id, "pause")

    def cancel(self, task_id: int) -> TaskRecord:
        return self._ask_for(task_id, "cancel")

    def resume(self, task_id: int) -> TaskRecord:
        record = self._require(task_id)
        if record.status == "waiting":
            raise TaskError(f"Task {task_id} is waiting for you: say \"approve task {task_id}\" or \"cancel task "
                            f"{task_id}\".")
        if record.status == "running" and record.requested == "pause":
            with self._db() as db:
                db.execute("UPDATE tasks SET requested = '' WHERE id = ?", (task_id,))
            return self._require(task_id)
        return self.move(task_id, "queued")

    def approve(self, task_id: int, yes: bool) -> TaskRecord:
        """Answer a waiting task: yes runs its waiting step (once), no cancels the task."""
        record = self._require(task_id)
        if record.status != "waiting":
            raise TaskError(f"Task {task_id} isn't waiting for you; it's {record.status}.")
        if not yes:
            return self.move(task_id, "cancelled", say=f"You declined step {record.checkpoint + 1}, so I stopped.")
        with self._db() as db:
            db.execute("UPDATE tasks SET approved = checkpoint WHERE id = ?", (task_id,))
        return self.move(task_id, "queued")

    def start_now(self, task_id: int) -> TaskRecord:
        """Don't wait for the conversation to end (Q-CONV3: "unless the owner says to start now")."""
        record = self._require(task_id)
        if record.status in FINISHED:
            raise TaskError(f"Task {task_id} is already {record.status}.")
        with self._db() as db:
            db.execute("UPDATE tasks SET deferred = 0, updated = ? WHERE id = ?", (self._now(), task_id))
        return self._require(task_id)

    def reprioritize(self, task_id: int, priority: int) -> TaskRecord:
        record = self._require(task_id)
        if record.status in FINISHED:
            raise TaskError(f"Task {task_id} is already {record.status}.")
        with self._db() as db:
            db.execute("UPDATE tasks SET priority = ?, updated = ? WHERE id = ?", (priority, self._now(), task_id))
        return self._require(task_id)

    def recover(self, repeatable: Callable[[str], bool]) -> list[TaskRecord]:
        """After a crash or restart: running tasks go back in the queue, or wait for the owner (see the module)."""
        recovered = []
        for record in self.tasks(("running",), limit=1000):
            step = record.steps[record.checkpoint] if record.checkpoint < len(record.steps) else None
            if step is not None and step.status == "started" and not repeatable(step.action):
                recovered.append(self.hold_step(record.id, record.checkpoint, (
                    f"I stopped in the middle of step {record.checkpoint + 1} ({step.action}) when Qwen restarted. "
                    f"Say \"approve task {record.id}\" to run that step again, or \"cancel task {record.id}\".")))
                continue
            if step is not None:
                with self._db() as db:
                    db.execute("UPDATE steps SET status = 'pending' WHERE task_id = ? AND position = ?",
                               (record.id, record.checkpoint))
            recovered.append(self.move(record.id, "queued"))
        return recovered

    # Inside ---------------------------------------------------------------------------------------------------------
    def _ask_for(self, task_id: int, what: str) -> TaskRecord:
        record = self._require(task_id)
        target = "paused" if what == "pause" else "cancelled"
        if record.status == "running":
            with self._db() as db:
                db.execute("UPDATE tasks SET requested = ?, updated = ? WHERE id = ?", (what, self._now(), task_id))
            return self._require(task_id)
        if record.status == target:
            return record
        return self.move(task_id, target)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()

    def _insert_steps(self, db: sqlite3.Connection, task_id: int, steps: Sequence[Step]) -> None:
        db.executemany("INSERT INTO steps (task_id, position, action, slots, why) VALUES (?, ?, ?, ?, ?)",
                       [(task_id, index, step.action, json.dumps(dict(step.slots)), step.why)
                        for index, step in enumerate(steps)])

    def _record(self, db: sqlite3.Connection, row: sqlite3.Row) -> TaskRecord:
        steps = tuple(Step(item["action"], json.loads(item["slots"]), item["why"], item["status"], item["say"],
                           item["show"])
                      for item in db.execute("SELECT * FROM steps WHERE task_id = ? ORDER BY position", (row["id"],)))
        return TaskRecord(row["id"], row["title"], row["goal"], row["source"], row["status"], row["priority"],
                          bool(row["planned"]), row["checkpoint"], row["approved"], row["requested"], row["question"],
                          row["note"], row["late"], bool(row["deferred"]), row["say"], row["show"], row["created"],
                          row["updated"], steps)

    def _require(self, task_id: int) -> TaskRecord:
        record = self.get(task_id)
        if record is None:
            raise TaskError(f"There's no task {task_id}.")
        return record

    def _status(self, db: sqlite3.Connection, task_id: int) -> str:
        row = db.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskError(f"There's no task {task_id}.")
        return str(row["status"])

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")


def _title(goal: str) -> str:
    words = " ".join(goal.split())
    return words if len(words) <= 60 else words[:57].rstrip() + "..."
