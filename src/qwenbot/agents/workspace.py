"""A project's folder on a NOCA target, as the coder and orchestrator see it.

Every operation goes through NOCA Lite (``noca task send``) to the target's terminal controller, so the sandbox
validates and records each one. The controller's contract (verified, docs/HANDOFF.md for the live check):
``POST /command/execute`` takes ``command``, ``timeout``, and ``working_directory`` and answers ``success``,
``output``, ``error``, and ``return_code``; ``POST /command/execute-async`` answers an ``operation_id`` to poll at
``GET /operation/{id}``; ``POST /file/read`` and ``/file/write`` take a ``path`` (and ``content``), and ``write``
doesn't create missing folders.

Guarantees:
- File tools stay inside the project folder: a path that resolves outside it is refused. (Commands can reach the
  whole VM; the VM is the boundary.)
- Output given back to a model is trimmed to its start and end, so a noisy build can't flood the context.
- A long command runs asynchronously and is polled, so a 30-minute build doesn't hit the 600-second request limit.
"""

from __future__ import annotations

import logging
import posixpath
import shlex
import time
from collections.abc import Callable
from typing import Any, Protocol

from ..noca.cli import LiteResponse, Noca, NocaError

log = logging.getLogger(__name__)

SYNC_LIMIT = 570
KEEP_HEAD, KEEP_TAIL = 2_000, 10_000
FINISHED = ("completed", "succeeded", "failed", "error", "cancelled", "timeout", "done")  # an async operation's end


class WorkspaceError(RuntimeError):
    """A file or command operation that failed for a reason worth telling the model or the owner."""


class Transport(Protocol):
    def request(self, service: str, method: str, path: str, body: Any = None, *, timeout: int = 120
                ) -> LiteResponse: ...


class LiteTransport:
    def __init__(self, noca: Noca, sandbox: str) -> None:
        self.noca, self.sandbox = noca, sandbox

    def request(self, service: str, method: str, path: str, body: Any = None, *, timeout: int = 120
                ) -> LiteResponse:
        try:
            return self.noca.send(self.sandbox, service, method, path, body, timeout=timeout)
        except NocaError as exc:
            if exc.code != "no_running_session":
                raise
        self.noca.session_start(self.sandbox)
        return self.noca.send(self.sandbox, service, method, path, body, timeout=timeout)


def trim(text: str) -> str:
    if len(text) <= KEEP_HEAD + KEEP_TAIL:
        return text
    cut = len(text) - KEEP_HEAD - KEEP_TAIL
    return f"{text[:KEEP_HEAD]}\n... [{cut} characters cut] ...\n{text[-KEEP_TAIL:]}"


class Workspace:
    def __init__(self, transport: Transport, root: str, *, command_timeout: int = 300,
                 sleep: Callable[[float], None] = time.sleep, trail: Callable[..., None] | None = None) -> None:
        self.transport, self.root = transport, root.rstrip("/") or "/"
        self.command_timeout = command_timeout
        self._sleep = sleep
        self._trail = trail  # the workspace window's trail (work/trail.py): each command, file, and checkpoint

    def _record(self, kind: str, text: str, detail: str = "", ok: bool | None = None) -> None:
        if self._trail is not None:
            try:
                self._trail(kind, text, detail, ok)
            except Exception:  # the trail is only shown; it never stops the work
                pass

    def resolve(self, path: str) -> str:
        joined = posixpath.normpath(posixpath.join(self.root, path or "."))
        if joined != self.root and not joined.startswith(self.root + "/"):
            raise WorkspaceError(f"{path} is outside the project folder; keep files under {self.root}.")
        return joined

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None,
            quiet: bool = False) -> tuple[int, str]:
        """Run ``command`` in the project folder (or ``cwd`` inside it); returns the exit code and the output. It goes
        on the trail unless it's ``quiet`` housekeeping."""
        code, output = self._run(command, cwd=cwd, timeout=timeout)
        if not quiet:
            self._record("command", command, output, code == 0)
        return code, output

    def _run(self, command: str, *, cwd: str | None, timeout: int | None) -> tuple[int, str]:
        limit = max(5, min(int(timeout or self.command_timeout), 4 * 3600))
        body = {"command": command, "timeout": limit, "working_directory": self.resolve(cwd or ".")}
        if limit <= SYNC_LIMIT:
            response = self.transport.request("terminal", "POST", "/command/execute", body, timeout=limit + 25)
            return _command_result(response)
        started = self.transport.request("terminal", "POST", "/command/execute-async", body, timeout=60)
        operation = _field(started.body, "operation_id")
        if not operation:
            raise WorkspaceError(f"The terminal didn't start the command (status {started.status}).")
        deadline, wait = time.monotonic() + limit + 60, 1.0
        while time.monotonic() < deadline:
            self._sleep(wait)
            wait = min(wait * 1.5, 10.0)
            polled = self.transport.request("terminal", "GET", f"/operation/{operation}", timeout=60)
            state = str(_field(polled.body, "status") or "").lower()
            if state in FINISHED:
                nested = _field(polled.body, "result") or polled.body
                return _command_result(LiteResponse(polled.status, nested))
        return 124, f"The command was still running after {limit} s."

    def read(self, path: str) -> str:
        full = self.resolve(path)
        response = self.transport.request("terminal", "POST", "/file/read", {"path": full}, timeout=60)
        body = response.body if isinstance(response.body, dict) else {"output": response.body}
        if response.status == 200 and body.get("success", True) is not False:
            content = body.get("content", body.get("output"))
            if isinstance(content, str):
                return content
        code, output = self.run(f"cat -- {shlex.quote(full)}", quiet=True)
        if code != 0:
            raise FileNotFoundError(f"{path} couldn't be read: {output.strip()[:300]}")
        return output

    def write(self, path: str, content: str) -> None:
        full = self.resolve(path)
        if len(content.encode()) > 512 * 1024:
            raise WorkspaceError(f"{path} would be over 512 KB; split it into smaller files.")
        self.run(f"mkdir -p -- {shlex.quote(posixpath.dirname(full))}", timeout=30, quiet=True)
        response = self.transport.request("terminal", "POST", "/file/write", {"path": full, "content": content},
                                          timeout=60)
        body = response.body if isinstance(response.body, dict) else {}
        if response.status != 200 or body.get("success") is False:
            raise WorkspaceError(f"{path} couldn't be written: {body.get('error') or response.status}")
        lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        self._record("file", posixpath.relpath(full, self.root), f"{lines} line{'s' if lines != 1 else ''}")

    def exists(self, path: str) -> bool:
        code, _ = self.run(f"test -e {shlex.quote(self.resolve(path))}", timeout=15, quiet=True)
        return code == 0

    def listing(self, path: str = "", depth: int = 2) -> str:
        where = shlex.quote(self.resolve(path))
        depth = max(1, min(int(depth), 6))
        code, output = self.run(
            f"find {where} -maxdepth {depth} \\( -name .git -o -name node_modules -o -name .venv -o -name "
            f"__pycache__ -o -name dist -o -name build \\) -prune -o -print | sed 's#^{self.root}/##' | head -400",
            timeout=30, quiet=True)
        return output.strip() or "(empty)"

    def ensure(self) -> None:
        """The project folder exists and is a git repository with an identity (the checkpoints need it)."""
        quoted = shlex.quote(self.root)
        code, output = self.transport_run(
            f"mkdir -p {quoted} && cd {quoted} && {{ git rev-parse --git-dir >/dev/null 2>&1 || git init -q; }} && "
            "{ git config user.name >/dev/null || git config user.name Qwen; } && "
            "{ git config user.email >/dev/null || git config user.email qwen@localhost; }")
        if code != 0:
            raise WorkspaceError(f"The project folder couldn't be prepared: {output.strip()[:300]}")

    def transport_run(self, command: str) -> tuple[int, str]:
        """``command`` before the project folder exists (so from /; the command changes folder itself)."""
        response = self.transport.request("terminal", "POST", "/command/execute",
                                          {"command": command, "timeout": 120, "working_directory": "/"}, timeout=150)
        return _command_result(response)

    def commit(self, message: str) -> str:
        """Commit everything as one checkpoint; returns the short commit id ("" when nothing changed)."""
        code, output = self.run(f"git add -A && (git diff --cached --quiet || git commit -qm {shlex.quote(message)})"
                                " && git rev-parse --short HEAD", timeout=120, quiet=True)
        commit = output.strip().splitlines()[-1] if code == 0 and output.strip() else ""
        if commit:
            self._record("commit", message, commit, True)
        return commit

    def diff(self, since: str = "") -> str:
        base = shlex.quote(since) if since else "$(git hash-object -t tree /dev/null)"
        code, stat = self.run(f"git add -A && git diff --cached --stat {base}", timeout=60, quiet=True)
        code2, full = self.run(f"git diff --cached {base} -- . ':(exclude)*.lock' | head -c 60000", timeout=60,
                               quiet=True)
        return trim((stat if code == 0 else "") + "\n" + (full if code2 == 0 else ""))


def _field(body: Any, name: str) -> Any:
    if isinstance(body, dict):
        if name in body:
            return body[name]
        for value in body.values():
            if isinstance(value, dict) and name in value:
                return value[name]
    return None


def _command_result(response: LiteResponse) -> tuple[int, str]:
    body = response.body if isinstance(response.body, dict) else {"output": str(response.body or "")}
    if response.status != 200:
        detail = body.get("detail") or body.get("error") or body
        raise WorkspaceError(f"The terminal refused the command ({response.status}): {str(detail)[:300]}")
    output = str(body.get("output") or "")
    error = str(body.get("error") or "")
    code = body.get("return_code")
    if not isinstance(code, int):
        code = 0 if body.get("success", True) else 1
    text = output + (("\n" if output and error else "") + error if error else "")
    return code, text
