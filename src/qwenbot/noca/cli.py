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
names the target. Errors become ``NocaError`` with NOCA's own error code when it gives one.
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

log = logging.getLogger(__name__)

_VM_NAME = re.compile(r"\b(vm-[a-z0-9][a-z0-9-]*)\b")
_URL = re.compile(r"https?://[^\s\"'<>]+")


class NocaError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", exit_code: int = 0) -> None:
        super().__init__(message)
        self.code, self.exit_code = code, exit_code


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
            code, message = _error_of(done.out) or ("", done.last_line())
            raise NocaError(f"`noca {' '.join(args[:3])}` failed: {message or 'no output'}", code=code,
                            exit_code=done.code)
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

    def sandbox_exists(self, name: str) -> bool:
        return self.call("sandbox", "info", name, check=False, timeout=60).ok

    def sandbox_create(self, name: str, tag: str, *, lite: bool = True) -> None:
        args = ["sandbox", "create", "--name", name, "--base-tag", tag, "--pull-policy", "always"]
        self.call(*args, *(["--lite"] if lite else []), timeout=1800, stdin="")

    def sandbox_link(self, name: str, target: str) -> None:
        self.call("sandbox", "link", name, target, timeout=600, stdin="")

    # Lite -----------------------------------------------------------------------------------------------------
    def session_start(self, sandbox: str) -> None:
        done = self.call("task", "session", "start", sandbox, check=False, timeout=120)
        if done.ok:
            return
        code = (_error_of(done.out) or ("", ""))[0]
        if code in ("session_running", "session_exists"):
            return
        raise NocaError(f"A Lite session on {sandbox} couldn't start: {done.last_line()}", code=code,
                        exit_code=done.code)

    def send(self, sandbox: str, service: str, method: str, path: str, body: Any = None, *,
             timeout: int = 120) -> LiteResponse:
        args = ["task", "send", sandbox, "--service", service, "--method", method, "--path", path,
                "--timeout", str(max(1, min(600, timeout))), "-o", "json"]
        if body is not None:
            args += ["--json", json.dumps(body)]
        done = self.call(*args, check=False, timeout=timeout + 60)
        result = _last_json(done.out)
        if not done.ok:
            code, message = _error_of(done.out) or ("", done.last_line())
            raise NocaError(message or f"`noca task send` failed with exit {done.code}.", code=code,
                            exit_code=done.code)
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


def _error_of(text: str) -> tuple[str, str] | None:
    result = _last_json(text)
    if not isinstance(result, dict):
        return None
    error = result.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or ""), str(error.get("message") or error.get("code") or "")
    if isinstance(error, str):
        return error, error
    return None


def quote_args(args: Sequence[str]) -> str:
    return " ".join(args)
