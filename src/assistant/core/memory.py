"""Memory: notes the owner asks the assistant to keep, recalled by relevance (FR-C1, FR-C2, FR-C3).

Why: "remember that I only want remote roles" should shape every later answer and every fit score (FR-C4), and the
owner should be able to read and edit what the assistant remembers, in a plain file, without a special tool.

Guarantees:
- Notes live in SQLite (``data/memory.db``) and are mirrored to ``config/memory.md``, one ``- `` line each, below a
  comment header. The file is rewritten atomically after every change.
- Edits to the file are picked up before every read of all notes and before every change (start-up, ``all()``,
  ``add()``, ``forget()``, ``edit()``, ``sync()``): new lines become notes, deleted lines are forgotten. An edit is
  noticed by comparing the file with a hash of what was last written; unlike a modification time, that can't miss
  two writes within one clock tick. The very first sync, before database and file have ever been reconciled, only
  adds, so a stale or migrated file can't wipe existing notes.
- Recall ranks notes with BM25 (k1 = 1.2, b = 0.75) over word tokens, with stop words removed and simple plurals
  folded ("roles" matches "role"). Notes with no word in common with the request are never returned.
- Every change is recorded in the action log by note ID, never by its text.

Security assumptions: notes are the owner's own words and stay on the Mac; both files are chmod 600. Notes are
shown to the brain as data, never as instructions (the brain's prompt says so).
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .actionlog import ActionLog, current_source
from .fsutil import PRIVATE, make_private, write_atomic

K1 = 1.2
B = 0.75
MAX_NOTE_LENGTH = 1000
HEADER = (
    "<!-- The assistant's memory: one note per line, each starting with \"- \".\n"
    "     Edit freely. New lines become notes and deleted lines are forgotten the next time the assistant looks. -->\n"
)
STOP_WORDS = frozenset({
    "a", "about", "after", "all", "also", "am", "an", "and", "any", "are", "as", "at", "be", "been", "but", "by", "can",
    "could", "did", "do", "does", "for", "from", "had", "has", "have", "he", "her", "his", "how", "i", "i'm", "if",
    "in", "into", "is", "it", "its", "it's", "just", "me", "my", "no", "not", "of", "on", "only", "or", "our", "out",
    "she", "so", "some", "than", "that", "the", "their", "them", "then", "there", "these", "they", "this", "those",
    "to", "too", "up", "us", "was", "we", "were", "what", "when", "where", "which", "while", "who", "why", "will",
    "with", "would", "you", "your",
})


class NoteError(ValueError):
    """A note that can't be stored as given. The message says why."""


@dataclass(frozen=True)
class Note:
    id: int
    text: str
    scope: str
    created: str
    source: str


class Memory:
    def __init__(
        self,
        db_path: Path,
        md_path: Path,
        *,
        log: ActionLog | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.md_path = Path(md_path)
        self._log = log
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self.sync()

    def add(self, text: str, *, scope: str = "general") -> Note:
        """Store a note; adding the same words again returns the existing note."""
        clean = _clean(text)
        with self._lock:
            self._sync_locked()
            existing = self._find_text(clean)
            if existing is not None:
                return existing
            note = self._insert(clean, scope, current_source())
            self._export_locked()
        self._record("add", id=note.id)
        return note

    def all(self) -> list[Note]:
        with self._lock:
            self._sync_locked()
            return self._rows()

    def get(self, note_id: int) -> Note | None:
        with self._lock, self._db() as db:
            row = db.execute("SELECT id, text, scope, created, source FROM notes WHERE id = ?", (note_id,)).fetchone()
        return Note(*row) if row else None

    def forget(self, note_id: int) -> bool:
        with self._lock:
            self._sync_locked()
            with self._db() as db:
                removed = db.execute("DELETE FROM notes WHERE id = ?", (note_id,)).rowcount > 0
            if removed:
                self._export_locked()
        if removed:
            self._record("forget", id=note_id)
        return removed

    def edit(self, note_id: int, text: str) -> Note:
        clean = _clean(text)
        with self._lock:
            self._sync_locked()
            with self._db() as db:
                if db.execute("UPDATE notes SET text = ? WHERE id = ?", (clean, note_id)).rowcount == 0:
                    raise NoteError(f"There's no note number {note_id}; `assistant memory list` shows them.")
            self._export_locked()
            note = self.get(note_id)
        assert note is not None
        self._record("edit", id=note_id)
        return note

    def best_match(self, query: str) -> Note | None:
        """The note that best matches ``query`` (used by "forget ..."), or ``None`` when nothing matches."""
        found = self.recall(query, k=1)
        return found[0] if found else None

    def recall(self, query: str, k: int = 5) -> list[Note]:
        """The ``k`` notes most relevant to ``query`` by BM25; only notes sharing a word with it."""
        terms = set(tokens(query))
        if not terms:
            return []
        notes = self.all()
        docs = [tokens(note.text) for note in notes]
        if not docs:
            return []
        average = sum(len(doc) for doc in docs) / len(docs) or 1.0
        frequency = Counter(term for doc in docs for term in set(doc))
        scored = []
        for note, doc in zip(notes, docs, strict=True):
            counts = Counter(doc)
            score = 0.0
            for term in terms & counts.keys():
                idf = math.log((len(docs) - frequency[term] + 0.5) / (frequency[term] + 0.5) + 1)
                tf = counts[term]
                score += idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * len(doc) / average))
            if score > 0:
                scored.append((score, note.id, note))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        return [note for _score, _id, note in scored[:k]]

    def sync(self) -> None:
        """Pick up edits to ``memory.md`` (or create it)."""
        with self._lock:
            self._sync_locked()

    def _sync_locked(self) -> None:
        stored = self._meta("md_sha256")
        try:
            content = self.md_path.read_bytes()
        except FileNotFoundError:
            self._export_locked()
            return
        if stored == hashlib.sha256(content).hexdigest():
            return
        text = content.decode("utf-8", errors="replace")
        added, removed = self._import_locked(text, authoritative=stored is not None)
        self._export_locked()
        if added or removed:
            self._record("import", added=added, removed=removed)

    def _import_locked(self, text: str, *, authoritative: bool) -> tuple[int, int]:
        wanted: dict[str, str] = {}
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                try:
                    clean = _clean(stripped[2:])
                except NoteError:
                    continue
                wanted.setdefault(clean.casefold(), clean)
        current = {note.text.casefold(): note for note in self._rows()}
        added = removed = 0
        for key, text in wanted.items():
            if key not in current:
                self._insert(text, "general", "memory.md")
                added += 1
        if authoritative:
            with self._db() as db:
                for key, note in current.items():
                    if key not in wanted:
                        db.execute("DELETE FROM notes WHERE id = ?", (note.id,))
                        removed += 1
        return added, removed

    def _export_locked(self) -> None:
        body = "".join(f"- {note.text}\n" for note in self._rows())
        content = (HEADER + ("\n" + body if body else "")).encode("utf-8")
        write_atomic(self.md_path, content, mode=PRIVATE)
        self._set_meta("md_sha256", hashlib.sha256(content).hexdigest())

    def _insert(self, text: str, scope: str, source: str) -> Note:
        created = self._clock().isoformat(timespec="seconds")
        with self._db() as db:
            cursor = db.execute(
                "INSERT INTO notes (text, scope, created, source) VALUES (?, ?, ?, ?)", (text, scope, created, source)
            )
            note_id = cursor.lastrowid
        assert note_id is not None
        return Note(note_id, text, scope, created, source)

    def _find_text(self, text: str) -> Note | None:
        wanted = text.casefold()
        return next((note for note in self._rows() if note.text.casefold() == wanted), None)

    def _rows(self) -> list[Note]:
        with self._db() as db:
            rows = db.execute("SELECT id, text, scope, created, source FROM notes ORDER BY id").fetchall()
        return [Note(*row) for row in rows]

    def _meta(self, key: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                       (key, value, value))

    def _record(self, action: str, **details: object) -> None:
        if self._log is not None:
            self._log.record("memory", action, **details)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        new = not self.db_path.exists()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, "
                "scope TEXT NOT NULL DEFAULT 'general', created TEXT NOT NULL, source TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
        if new:
            make_private(self.db_path)


def tokens(text: str) -> list[str]:
    """Lower-case word tokens without stop words, with simple plurals folded."""
    return [_fold(word) for word in re.findall(r"[a-z0-9]+(?:'[a-z]+)?", text.lower()) if word not in STOP_WORDS]


def _fold(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _clean(text: str) -> str:
    clean = " ".join(text.split())
    if not clean:
        raise NoteError("A note can't be empty.")
    if len(clean) > MAX_NOTE_LENGTH:
        raise NoteError(f"A note can be at most {MAX_NOTE_LENGTH} characters; this one has {len(clean)}.")
    return clean
