"""The work store: projects, their milestones, a log of every step, and approvals, in ``data/qwen.db`` (SQLite).

Why SQLite (as the old project's task queue): a project runs for hours and must survive a crash, a restart, or the
Mac sleeping. The checkpoint is the milestone: a milestone is marked done only after the orchestrator accepted it
and the workbench committed it to git, so a restarted project redoes at most the milestone it was in.

Guarantees:
- Every write is one transaction under one lock; readers get plain dataclasses, never live rows.
- An approval is decided exactly once (``decide`` returns False for a second decision).
- Log entries are capped (``text`` 300 characters, ``detail`` 4,000) so a chatty build can't bloat the database.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ACTIVE = ("queued", "designing", "planning", "building", "waiting")
FINISHED = ("done", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, brief TEXT NOT NULL, slug TEXT NOT NULL,
  status TEXT NOT NULL, phase TEXT NOT NULL DEFAULT '', design TEXT NOT NULL DEFAULT '',
  current INTEGER NOT NULL DEFAULT 0, question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '', delivered_to TEXT NOT NULL DEFAULT '', paused INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS milestones (
  project_id TEXT NOT NULL, idx INTEGER NOT NULL, title TEXT NOT NULL, goal TEXT NOT NULL,
  acceptance TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  summary TEXT NOT NULL DEFAULT '', commit_id TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
  PRIMARY KEY (project_id, idx)
);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, idx INTEGER NOT NULL, at REAL NOT NULL,
  actor TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS steps_project ON steps (project_id, id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
  fingerprint TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, decided REAL NOT NULL DEFAULT 0,
  decided_by TEXT NOT NULL DEFAULT ''
);
"""


@dataclass
class Milestone:
    project_id: str
    idx: int
    title: str
    goal: str
    acceptance: dict[str, Any]
    status: str = "pending"
    attempts: int = 0
    summary: str = ""
    commit_id: str = ""


@dataclass
class Project:
    id: str
    title: str
    brief: str
    slug: str
    status: str
    phase: str = ""
    design: str = ""
    current: int = 0
    question: str = ""
    answer: str = ""
    error: str = ""
    delivered_to: str = ""
    paused: bool = False
    priority: int = 0
    created: float = 0.0
    updated: float = 0.0
    coder: str = ""
    tokens: int = 0
    compare_group: str = ""
    started: float = 0.0
    finished: float = 0.0
    milestones: list[Milestone] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.status in ACTIVE

    def progress(self) -> tuple[int, int]:
        return sum(1 for m in self.milestones if m.status == "done"), len(self.milestones)


@dataclass
class Approval:
    id: str
    project_id: str
    kind: str
    title: str
    detail: str
    status: str
    created: float
    decided_by: str = ""


@dataclass
class Step:
    id: int
    project_id: str
    idx: int
    at: float
    actor: str
    kind: str
    text: str
    detail: str


class Store:
    def __init__(self, path: Path, *, clock: Any = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Columns added after the first release, added to an older database in place."""
        have = {row[1] for row in self._db.execute("PRAGMA table_info(projects)")}
        for column, kind in (("coder", "TEXT NOT NULL DEFAULT ''"), ("tokens", "INTEGER NOT NULL DEFAULT 0"),
                             ("compare_group", "TEXT NOT NULL DEFAULT ''"), ("started", "REAL NOT NULL DEFAULT 0"),
                             ("finished", "REAL NOT NULL DEFAULT 0")):
            if column not in have:
                self._db.execute(f"ALTER TABLE projects ADD COLUMN {column} {kind}")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    # Projects -------------------------------------------------------------------------------------------------------
    def create_project(self, title: str, brief: str, *, coder: str = "", group: str = "") -> Project:
        now = self._clock()
        project_id = secrets.token_hex(4)
        slug = _slug(title) or f"project-{project_id}"
        with self._tx() as db:
            taken = {row[0] for row in db.execute("SELECT slug FROM projects")}
            base, n = slug, 2
            while slug in taken:
                slug, n = f"{base}-{n}", n + 1
            db.execute("INSERT INTO projects (id, title, brief, slug, status, created, updated, coder, compare_group) "
                       "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
                       (project_id, title.strip()[:120], brief.strip(), slug, now, now, coder, group))
        project = self.project(project_id)
        assert project is not None
        return project

    def project(self, project_id: str) -> Project | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                return None
            project = _project(row)
            project.milestones = self.milestones(project_id)
            return project

    def find(self, words: str) -> Project | None:
        """The project the owner means: by id, else the most recent whose title shares the most words."""
        if project := self.project(words.strip()):
            return project
        wanted = set(_slug(words).split("-")) - {""}
        best, score = None, 0
        for project in self.projects():
            overlap = len(wanted & set(project.slug.split("-")))
            if overlap > score:
                best, score = project, overlap
        return best

    def projects(self, *, active_only: bool = False, limit: int = 50) -> list[Project]:
        query = "SELECT * FROM projects"
        if active_only:
            query += f" WHERE status IN ({','.join('?' * len(ACTIVE))})"
        query += " ORDER BY updated DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(query, (*ACTIVE, limit) if active_only else (limit,)).fetchall()
            found = [_project(row) for row in rows]
            for project in found:
                project.milestones = self.milestones(project.id)
            return found

    def update(self, project_id: str, **fields: Any) -> None:
        allowed = {"title", "status", "phase", "design", "current", "question", "answer", "error", "delivered_to",
                   "paused", "priority", "started", "finished"}
        unknown = set(fields) - allowed
        if unknown:
            raise KeyError(f"Not project fields: {sorted(unknown)}")
        if not fields:
            return
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self._tx() as db:
            db.execute(f"UPDATE projects SET {columns}, updated = ? WHERE id = ?",
                       (*[int(v) if isinstance(v, bool) else v for v in fields.values()], self._clock(), project_id))

    def add_tokens(self, project_id: str, count: int) -> None:
        if count > 0:
            with self._tx() as db:
                db.execute("UPDATE projects SET tokens = tokens + ? WHERE id = ?", (int(count), project_id))

    def group(self, group: str) -> list[Project]:
        with self._lock:
            rows = self._db.execute("SELECT id FROM projects WHERE compare_group = ? ORDER BY created",
                                    (group,)).fetchall()
        return [project for row in rows if (project := self.project(row[0])) is not None]

    def next_runnable(self) -> Project | None:
        """The project to work on next: active, not paused, not waiting on the owner; highest priority, oldest."""
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM projects WHERE status IN ('queued','designing','planning','building') AND paused = 0 "
                "ORDER BY priority DESC, created ASC LIMIT 1").fetchone()
        return self.project(row[0]) if row else None

    # Milestones -----------------------------------------------------------------------------------------------------
    def set_plan(self, project_id: str, milestones: Sequence[dict[str, Any]]) -> None:
        now = self._clock()
        with self._tx() as db:
            db.execute("DELETE FROM milestones WHERE project_id = ?", (project_id,))
            for idx, item in enumerate(milestones):
                db.execute("INSERT INTO milestones (project_id, idx, title, goal, acceptance, updated) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (project_id, idx, str(item["title"])[:200], str(item["goal"]),
                            json.dumps(item.get("acceptance") or {}), now))

    def milestones(self, project_id: str) -> list[Milestone]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY idx",
                                    (project_id,)).fetchall()
        return [Milestone(row["project_id"], row["idx"], row["title"], row["goal"], json.loads(row["acceptance"]),
                          row["status"], row["attempts"], row["summary"], row["commit_id"]) for row in rows]

    def update_milestone(self, project_id: str, idx: int, **fields: Any) -> None:
        allowed = {"status", "attempts", "summary", "commit_id"}
        if set(fields) - allowed:
            raise KeyError(f"Not milestone fields: {sorted(set(fields) - allowed)}")
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self._tx() as db:
            db.execute(f"UPDATE milestones SET {columns}, updated = ? WHERE project_id = ? AND idx = ?",
                       (*fields.values(), self._clock(), project_id, idx))

    # The step log ---------------------------------------------------------------------------------------------------
    def log(self, project_id: str, idx: int, actor: str, kind: str, text: str, detail: str = "") -> None:
        with self._tx() as db:
            db.execute("INSERT INTO steps (project_id, idx, at, actor, kind, text, detail) VALUES (?,?,?,?,?,?,?)",
                       (project_id, idx, self._clock(), actor, kind, " ".join(text.split())[:300], detail[:4000]))

    def steps(self, project_id: str, *, limit: int = 40) -> list[Step]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM steps WHERE project_id = ? ORDER BY id DESC LIMIT ?",
                                    (project_id, limit)).fetchall()
        return [Step(r["id"], r["project_id"], r["idx"], r["at"], r["actor"], r["kind"], r["text"], r["detail"])
                for r in reversed(rows)]

    # Approvals ------------------------------------------------------------------------------------------------------
    def request_approval(self, project_id: str, kind: str, title: str, detail: str) -> Approval:
        """A pending approval for this exact request, reusing one that already exists (after a restart)."""
        fingerprint = hashlib.sha256(f"{project_id}\0{kind}\0{detail}".encode()).hexdigest()
        with self._tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE fingerprint = ? AND status IN ('pending', 'approved') "
                             "ORDER BY created DESC LIMIT 1", (fingerprint,)).fetchone()
            if row is None:
                approval_id = secrets.token_hex(3)
                db.execute("INSERT INTO approvals (id, project_id, kind, title, detail, fingerprint, status, created) "
                           "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                           (approval_id, project_id, kind, title[:200], detail[:4000], fingerprint, self._clock()))
                row = db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return _approval(row)

    def approval(self, approval_id: str) -> Approval | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return _approval(row) if row else None

    def pending_approvals(self) -> list[Approval]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM approvals WHERE status = 'pending' ORDER BY created").fetchall()
        return [_approval(row) for row in rows]

    def granted(self, project_id: str, kind: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM approvals WHERE project_id = ? AND kind = ? AND status = "
                                   "'approved' LIMIT 1", (project_id, kind)).fetchone()
        return row is not None

    def decide(self, approval_id: str, approved: bool, *, by: str) -> bool:
        with self._tx() as db:
            changed = db.execute("UPDATE approvals SET status = ?, decided = ?, decided_by = ? "
                                 "WHERE id = ? AND status = 'pending'",
                                 ("approved" if approved else "declined", self._clock(), by[:40], approval_id))
            return changed.rowcount == 1

    def consume(self, approval_id: str) -> None:
        """An approved request has been carried out: it can't be reused for the next identical one."""
        with self._tx() as db:
            db.execute("UPDATE approvals SET status = 'used' WHERE id = ? AND status = 'approved'", (approval_id,))


def _slug(text: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in text)
    return "-".join(part for part in cleaned.split("-") if part)[:48].strip("-")


def _project(row: sqlite3.Row) -> Project:
    return Project(row["id"], row["title"], row["brief"], row["slug"], row["status"], row["phase"], row["design"],
                   row["current"], row["question"], row["answer"], row["error"], row["delivered_to"],
                   bool(row["paused"]), row["priority"], row["created"], row["updated"], row["coder"],
                   row["tokens"], row["compare_group"], row["started"], row["finished"])


def _approval(row: sqlite3.Row) -> Approval:
    return Approval(row["id"], row["project_id"], row["kind"], row["title"], row["detail"], row["status"],
                    row["created"], row["decided_by"])
