"""Reports the assistant writes, saved as Markdown with an index (FR-E3).

Why: an in-depth research report or a weekly summary is something to read later, on any paired device. Each is a
Markdown file in ``data/artifacts/``, listed in ``index.json``, and served by the voice server at
``/artifacts/<name>``.

Guarantees:
- Names come from the date and the title (``2026-12-13-rust-async-runtimes.md``), plain ASCII, made unique with
  ``-2``, ``-3``, and so on. A name must match ``^[\\w.-]+\\.md$`` in ASCII and may not start with a dot, so it can't
  hold a slash or climb out of the folder. ``load()`` also checks that the resolved path is inside the folder, which
  stops a symbolic link from pointing elsewhere.
- Reports and the index are written atomically. A missing index is rebuilt from the files themselves.
- Every report saved is recorded in the action log by name.

Security assumptions: report text may quote web pages. It is stored as written and must be escaped when it is
rendered, which is the voice server's job; nothing here interprets the Markdown.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from .actionlog import ActionLog
from .fsutil import read_json, write_atomic, write_json
from .plugin import Reply

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.md")


class ArtifactNotFound(LookupError):
    """There's no report by that name (or the name isn't a valid report name)."""


@dataclass(frozen=True)
class Artifact:
    name: str
    title: str
    created: str
    source: str
    size: int

    @property
    def link(self) -> str:
        return f"/artifacts/{self.name}"


class Artifacts:
    def __init__(
        self, folder: Path, *, log: ActionLog | None = None, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.folder = Path(folder)
        self._log = log
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._lock = threading.Lock()

    def save(self, title: str, markdown: str, *, source: str = "", image: bytes | None = None) -> Artifact:
        """Save a report; with ``image`` (PNG bytes), also save the picture beside it, which ``{image}`` in the
        Markdown links to."""
        clean_title = " ".join(title.split()) or "Report"
        with self._lock:
            index = self._index()
            now = self._clock()
            stem = f"{now:%Y-%m-%d}-{slugify(clean_title)}"
            taken = {artifact.name for artifact in index} | {path.name for path in self.folder.glob("*.md")}
            name, number = f"{stem}.md", 2
            while name in taken:
                name, number = f"{stem}-{number}.md", number + 1
            if image is not None:
                if not image.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Only PNG images can be saved.")
                write_atomic(self.folder / (name[:-3] + ".png"), image)
                markdown = markdown.replace("{image}", f"/artifacts/{name[:-3]}.png")
            body = markdown if markdown.endswith("\n") else markdown + "\n"
            write_atomic(self.folder / name, body)
            artifact = Artifact(name, clean_title, now.isoformat(timespec="seconds"), source, len(body.encode("utf-8")))
            self._write_index([artifact, *index])
        if self._log is not None:
            self._log.record("artifacts", "save", name=name)
        return artifact

    def recent(self, limit: int = 10) -> list[Artifact]:
        with self._lock:
            return self._index()[:limit]

    def since(self, when: datetime) -> list[Artifact]:
        with self._lock:
            return [artifact for artifact in self._index() if datetime.fromisoformat(artifact.created) >= when]

    def image(self, name: str) -> bytes:
        """A saved picture's bytes, by file name; anything that isn't a saved PNG here is not found."""
        if not _IMAGE.fullmatch(name) or not (self.folder / name).is_file():
            raise ArtifactNotFound(name)
        return (self.folder / name).read_bytes()

    def load(self, name: str) -> str:
        """The report's Markdown. Raises ``ArtifactNotFound`` for a missing report or an invalid name."""
        if not _NAME.fullmatch(name):
            raise ArtifactNotFound(name)
        path = self.folder / name
        try:
            if path.resolve().parent != self.folder.resolve():
                raise ArtifactNotFound(name)
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ArtifactNotFound(name) from exc

    def describe(self, limit: int = 5) -> Reply:
        """The answer to "show my reports": a short spoken line, and links on screen."""
        newest = self.recent(limit)
        if not newest:
            return Reply("You don't have any reports yet.")
        count = len(self.recent(10_000))
        lines = [f"- [{artifact.title}]({artifact.link}), {_day(artifact.created)}" for artifact in newest]
        say = f"You have {count} report{'s' if count != 1 else ''}. The newest is {newest[0].title}."
        return Reply(say, "\n".join(lines))

    def _index(self) -> list[Artifact]:
        path = self.folder / "index.json"
        if not path.exists():
            return self._rebuild()
        return [Artifact(**entry) for entry in read_json(path, [])]

    def _write_index(self, index: list[Artifact]) -> None:
        write_json(self.folder / "index.json", [asdict(artifact) for artifact in index])

    def _rebuild(self) -> list[Artifact]:
        found = []
        for path in self.folder.glob("*.md") if self.folder.exists() else []:
            if not _NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), path.stem)
            created = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
            found.append(Artifact(path.name, title, created, "", len(text.encode("utf-8"))))
        found.sort(key=lambda artifact: artifact.created, reverse=True)
        if found:
            self._write_index(found)
        return found


def slugify(text: str, limit: int = 60) -> str:
    """Lower-case ASCII words joined by hyphens, for file names."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return slug[:limit].rstrip("-") or "report"


def _day(created: str) -> str:
    moment = datetime.fromisoformat(created)
    return f"{moment:%b} {moment.day}"


_IMAGE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.png")
