"""The ``noca`` command, as Qwen uses it (NVIDIA-Labs Open Computer Agent, v0.0.x; decision 6 in docs/DESIGN.md).

Verified December 2026 against NOCA's documentation, README, and issues (each a live check in docs/HANDOFF.md):
- ``noca gateway start``; ``noca router provider create --name N --type local --base-url URL`` (the URL is the
  endpoint's origin; the router appends ``/v1/chat/completions``); ``noca router route add --alias A --provider N
  --model M --timeout S``; ``noca router start`` / ``status``; ``noca router route list``.
- ``noca vm create --service-tag TAG`` (a Multipass Ubuntu desktop; prints its name, ``vm-...``, and a "View
  desktop" link); ``noca vm add local --service-tag TAG`` (this Mac as a target).
- ``noca sandbox create --name N --base-tag TAG --pull-policy always [--lite]``; ``noca sandbox link N VM``;
  ``noca sandbox info N``.
- Lite: ``noca task session start SB``; ``noca task send SB --service terminal --method POST --path /command/execute
  --json BODY [--timeout S] -o json``, which prints one JSON result whose ``data`` holds ``status_code`` and ``body``.

Not documented, so read defensively: the exact result envelope (``ok``/``error`` keys), and how ``vm add local``
names the target.

Errors become ``NocaError``. Its code is NOCA's own error code, read from the JSON result on either stream, or from
the text form that commands print without ``-o json`` (seen live: ``Error: noca-agent: session_running:
session_running`` on stderr). Its message is one line naming the whole command, so it can be shown or spoken. NOCA's
last lines of output, scrubbed of secrets, go in ``detail`` and in a note (``add_note``), which tracebacks in the
logs include and the setup steps print, because the reason a step failed is usually above NOCA's last line (seen
live: a failed ``vm create`` whose last line was only ``exit status 255``).

Services on a target (verified against NOCA's CLI README): ``noca vm services start NAME`` starts or puts right the
active bundle without new credentials, is idempotent, and waits for authenticated readiness; ``noca vm services
status NAME --output json`` gives ``state``: running, degraded (desktop capture unavailable; terminal work still
runs), partial, stopped, conflict, unreachable, or error.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..util.procs import Done, run, which
from ..util.redact import scrub

log = logging.getLogger(__name__)

_VM_NAME = re.compile(r"\b(vm-[a-z0-9][a-z0-9-]*)\b")
_URL = re.compile(r"https?://[^\s\"'<>]+")
_AGENT_ERROR = re.compile(r"\bnoca-agent: ([a-z][a-z0-9_]*): ?([^\n]*)")
_ERROR_LINE = re.compile(r"^Error:\s*(.+)$")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SESSION_UP = ("session_running", "session_exists")  # "a Lite session is already running": what start wants
DETAIL_LINES = 25  # NOCA's last lines kept in an error; vm create prints about 25 when it succeeds


class NocaError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", exit_code: int = 0, detail: str = "") -> None:
        super().__init__(message)
        self.code, self.exit_code, self.detail = code, exit_code, detail


@dataclass(frozen=True)
class LiteResponse:
    status: int
    body: Any


class Noca:
    def __init__(self, binary: str | None = None, *, runner: Callable[..., Done] = run,
                 docker_host: str | None = None) -> None:
        self.binary = binary or which("noca") or "noca"
        self._run = runner
        default_socket = os.path.expanduser("~/.colima/default/docker.sock")
        self.env = {"DOCKER_HOST": docker_host or os.environ.get("DOCKER_HOST") or f"unix://{default_socket}"}

    def available(self) -> bool:
        return self.call("version", check=False, timeout=15).ok

    def call(self, *args: str, timeout: float = 300, stdin: str | None = None, check: bool = True) -> Done:
        done = self._run([self.binary, *args], timeout=timeout, stdin=stdin, env=self.env)
        if check and not done.ok:
            raise _failure(done, f"`noca {_shown(args)}` failed (exit {done.code})")
        return done

    # Router -----------------------------------------------------------------------------------------------------
    def gateway_start(self) -> None:
        self.call("gateway", "start", timeout=600)

    def router_ready(self, provider: str, base_url: str, routes: dict[str, str], timeout: int = 600) -> None:
        """Make the router send ``routes`` (alias -> model) to ``base_url``, creating or updating as needed."""
        providers = self.call("router", "provider", "list", check=False).out
        if re.search(rf"(?m)^\s*{re.escape(provider)}\b", providers):
            self.call("router", "provider", "update", provider, "--base-url", base_url)
        else:
            self.call("router", "provider", "create", "--name", provider, "--type", "local", "--base-url", base_url)
        listed = self.call("router", "route", "list", check=False).out
        for alias, model in routes.items():
            verb = "update" if re.search(rf"(?m)^\s*{re.escape(alias)}\s", listed) else "add"
            if verb == "add":
                self.call("router", "route", "add", "--alias", alias, "--provider", provider, "--model", model,
                          "--timeout", str(timeout))
            else:
                self.call("router", "route", "update", alias, "--model", model, "--timeout", str(timeout))
        status = self.call("router", "status", check=False)
        if "running" not in status.out.lower():
            self.call("router", "start")

    # Targets and sandboxes ----------------------------------------------------------------------------------
    def vm_create(self, tag: str) -> tuple[str, str]:
        """A new Multipass desktop for the workbench: its name and its "View desktop" link (or "")."""
        done = self.call("vm", "create", "--service-tag", tag, timeout=3600)
        text = done.out + "\n" + done.err
        names = _VM_NAME.findall(text)
        names = [name for name in names if name != "vm-base"]
        if not names:
            raise NocaError("`noca vm create` finished but didn't name the VM; run `noca vm list` and set "
                            "noca.workbench_vm in qwen.yaml.")
        urls = _URL.findall(text)
        return names[-1], urls[-1] if urls else ""

    def vm_add_local(self, tag: str) -> str:
        done = self.call("vm", "add", "local", "--service-tag", tag, timeout=1800)
        names = _VM_NAME.findall(done.out + "\n" + done.err)
        return names[-1] if names else "local"

    def services_start(self, target: str) -> None:
        """Start NOCA's services on ``target`` (a VM name, or ``local``); NOCA returns once they answer."""
        self.call("vm", "services", "start", target, timeout=600)

    def services_state(self, target: str) -> str:
        """How NOCA's services on ``target`` are (``running``, ``degraded``, ``stopped``, ...); "" if unknown."""
        done = self.call("vm", "services", "status", target, "--output", "json", check=False, timeout=120)
        result = _last_json(done.out) or _last_json(done.err)
        if isinstance(result, dict):
            data = result["data"] if isinstance(result.get("data"), dict) else result
            return str(data.get("state") or result.get("state") or "").strip().lower()
        match = re.search(r"(?im)\bstate:\s*([a-z]+)", f"{done.out}\n{done.err}")
        return match.group(1).lower() if match else ""

    def sandbox_exists(self, name: str) -> bool:
        return self.call("sandbox", "info", name, check=False, timeout=60).ok

    def sandbox_create(self, name: str, tag: str, *, lite: bool = True) -> None:
        args = ["sandbox", "create", "--name", name, "--base-tag", tag, "--pull-policy", "always"]
        self.call(*args, *(["--lite"] if lite else []), timeout=1800, stdin="")

    def sandbox_link(self, name: str, target: str) -> None:
        self.call("sandbox", "link", name, target, timeout=600, stdin="")

    # Lite -----------------------------------------------------------------------------------------------------
    def session_start(self, sandbox: str) -> None:
        """Make sure a Lite session runs on ``sandbox``; one that's already running is what we want."""
        done = self.call("task", "session", "start", sandbox, check=False, timeout=120)
        if done.ok:
            return
        code = (_error_of(done) or ("", ""))[0]
        if code in _SESSION_UP or _mentions(done, _SESSION_UP):
            return
        raise _failure(done, f"A Lite session on {sandbox} couldn't start (exit {done.code})")

    def send(self, sandbox: str, service: str, method: str, path: str, body: Any = None, *,
             timeout: int = 120) -> LiteResponse:
        args = ["task", "send", sandbox, "--service", service, "--method", method, "--path", path,
                "--timeout", str(max(1, min(600, timeout))), "-o", "json"]
        if body is not None:
            args += ["--json", json.dumps(body)]
        done = self.call(*args, check=False, timeout=timeout + 60)
        if not done.ok:  # the summary leaves out --json: the body can be a whole file
            raise _failure(done, f"`noca task send {sandbox} --service {service} {method} {path}` failed "
                                 f"(exit {done.code})")
        result = _last_json(done.out)
        data = result.get("data", result) if isinstance(result, dict) else {}
        if not isinstance(data, dict) or "status_code" not in data:
            raise NocaError("`noca task send` printed something Qwen can't read; see docs/HANDOFF.md.",
                            code="unreadable")
        return LiteResponse(int(data.get("status_code") or 0), data.get("body"))


def _last_json(text: str) -> Any:
    """The last top-level JSON object in ``text`` (NOCA prints one result; logs may come before it)."""
    decoder = json.JSONDecoder()
    found: Any = None
    index = 0
    while index < len(text):
        if text[index] == "{":
            try:
                value, end = decoder.raw_decode(text, index)
            except ValueError:
                index += 1
                continue
            found, index = value, end
            continue
        index += 1
    return found


def _json_error(text: str) -> tuple[str, str] | None:
    result = _last_json(text)
    if not isinstance(result, dict):
        return None
    error = result.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or ""), str(error.get("message") or error.get("code") or "")
    if isinstance(error, str):
        return error, error
    return None


def _error_of(done: Done) -> tuple[str, str] | None:
    """NOCA's error code and message: from a JSON result on either stream, else from the text form commands
    print without ``-o json`` (``Error: noca-agent: session_running: session_running``)."""
    for text in (done.out, done.err):
        if found := _json_error(text):
            return found
    for text in (done.err, done.out):
        if matches := _AGENT_ERROR.findall(_ANSI.sub("", text)):
            code, message = matches[-1]
            return code, message.strip() or code
    return None


def _mentions(done: Done, words: Sequence[str]) -> bool:
    return re.search(rf"\b(?:{'|'.join(map(re.escape, words))})\b", f"{done.out}\n{done.err}") is not None


def _lines(text: str) -> list[str]:
    """Printable lines: colours removed, a progress bar's \\r redraws reduced to their last state."""
    lines = (line.rsplit("\r", 1)[-1].strip() for line in _ANSI.sub("", text).splitlines())
    return [line for line in lines if line]


def _headline(done: Done) -> str:
    """The line that says what went wrong: the last ``Error:`` line, else the last line."""
    for text in (done.err, done.out):
        for line in reversed(_lines(text)):
            if match := _ERROR_LINE.match(line):
                return match.group(1)
    return done.last_line()


def _failure(done: Done, summary: str) -> NocaError:
    """A one-line ``NocaError`` saying what failed and why, with what NOCA printed before it gave up as a note."""
    code, message = _error_of(done) or ("", _headline(done))
    message = " ".join(message.split())[:300]
    output = _lines(done.out) + _lines(done.err)
    shown = [line if len(line) <= 300 else line[:297] + "..." for line in output[-DETAIL_LINES:]]
    if shown and shown[-1] in (message, f"Error: {message}"):
        shown.pop()  # already in the message
    detail = scrub("\n".join((["..."] if shown and len(output) > DETAIL_LINES else []) + shown))
    error = NocaError(scrub(f"{summary}: {message}" if message else f"{summary}, with no output."), code=code,
                      exit_code=done.code, detail=detail)
    if detail:
        error.add_note(f"NOCA printed:\n{detail}")
    return error


def _shown(args: Sequence[str]) -> str:
    """The command as typed, with long values (a JSON body, a file) shortened."""
    parts = (arg if len(arg) <= 80 else arg[:77] + "..." for arg in args)
    return " ".join(part if part and not re.search(r"[\s'\"]", part) else json.dumps(part) for part in parts)


def quote_args(args: Sequence[str]) -> str:
    return " ".join(args)
