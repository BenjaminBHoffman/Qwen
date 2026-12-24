"""File helpers for state that must survive crashes and stay private.

Why: the assistant keeps its state in small JSON, Markdown, and YAML files under ``$ASSISTANT_HOME``. A crash, a
full disk, or a power cut in the middle of a write must never leave a half-written file, because the next start
would read garbage; for ``devices.json`` that could lock the owner out of every paired device.

Guarantees:
- ``write_atomic`` replaces the target in one step (``os.replace`` is atomic within a file system on POSIX), so
  readers see either the old content or the new, never a mix.
- The temporary file is created with mode 0o600 by ``mkstemp`` and gets its final mode only after the data is
  written, so a secret file is never readable by other users, not even briefly.
- Data is fsynced before the rename and the folder after it, so a completed call survives a power cut.

Security assumptions: the home folder belongs to the owner. These helpers don't defend against another process of
the same user racing on the same paths.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

PRIVATE = 0o600
PUBLIC = 0o644


class StateFileError(Exception):
    """A state file exists but can't be read. The message names the file and the fix."""


def write_atomic(path: Path, data: str | bytes, *, mode: int = PUBLIC) -> None:
    """Write ``data`` to ``path`` in one atomic step, creating parent folders as needed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    _fsync_folder(path.parent)


def write_json(path: Path, value: Any, *, mode: int = PUBLIC) -> None:
    """Write ``value`` as indented JSON, atomically."""
    write_atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n", mode=mode)


def read_json(path: Path, default: Any) -> Any:
    """Read JSON from ``path``, or return ``default`` when the file doesn't exist.

    A damaged file raises ``StateFileError`` instead of being silently replaced, because quietly starting fresh
    could lose state the owner cares about (paired devices, delivered events).
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateFileError(
            f"{path} is damaged (line {exc.lineno}: {exc.msg}). Move it aside, for example with "
            f"`mv '{path}' '{path}.broken'`, and the assistant will start that file fresh."
        ) from exc


def make_private(path: Path) -> None:
    """Set an existing file to chmod 600 (NFR-2.3)."""
    os.chmod(path, PRIVATE)


def _fsync_folder(folder: Path) -> None:
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
