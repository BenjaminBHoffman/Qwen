"""Watching the workbench (decision 43): its desktop, in Qwen's own window, through a tunnel Qwen keeps open.

``noca vm create`` prints a "View desktop" link, ``http://127.0.0.1:<port>/vnc.html``, served by a localhost tunnel to
the VM's noVNC (port 6080 inside it) that it starts detached (verified against NOCA's CLI README, December 2026).
Nothing starts that tunnel again: after the Mac restarts, the workbench is stopped and started, or the helper exits,
the saved link points at nothing, which is the page that "can't be loaded". So Qwen runs the tunnel itself, with
``noca vm tunnel VM --local-port PORT`` (documented: it uses NOCA's stored SSH password and stays in the foreground),
as the core's own child, on a port of Qwen's (``noca.desktop_port``, 47650). It starts when the desktop is asked for,
again whenever it stops answering, and stops with the core or the workbench. It's given the whole environment, as
every command is (util/procs.py): found live, the tunnel started with only noca's DOCKER_HOST failed at once with
"$HOME is not defined", since NOCA keeps its credentials under ~/.noca.

The tunnel connects to the VM's address on this Mac's local network, and since macOS 15 a program that an app starts
may do that only once the owner has allowed the app under Privacy & Security > Local Network; refused, it fails with
"no route to host", and macOS doesn't always ask (found live). So the app asks first, through the Network framework,
which is what makes macOS show its question (Qwen.app's LocalNetwork.swift), and a refusal here says where to allow it.
"No route to host" can also mean NOCA still has the VM at an address Multipass has since moved it from; that's told
apart by comparing NOCA's address with the VM's own.

noVNC asks for the VM's VNC password, which NOCA keeps (``noca vm credentials VM``). Qwen reads it there when it can,
keeps it in memory only, and puts it in the link's fragment (``#password=...``), which noVNC reads inside the page and
which is never sent anywhere, so the window connects by itself. The link goes only to the Mac app (an /api route,
never a paired device's), and is never logged. Where the password can't be read, noVNC asks for it, and the app says
where to find it.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from ..util import net
from ..util.procs import environment
from .cli import Noca, NocaError

log = logging.getLogger(__name__)

PORT = 47650
# A row of ``noca vm credentials``' table: its name, a separator (a bar, a colon, an equals sign, or a wide gap), and
# its value, kept whole (a password can end in "=" or "!"); or a one-word name and its value, one space apart.
_ROW = re.compile(r"^[\s|]*(?P<key>[A-Za-z][A-Za-z0-9_ .-]*?)\s*(?:\||:|=|\t|\s{2,})\s*(?P<value>.*?)[\s|]*$")
_PAIR = re.compile(r"^[\s|]*(?P<key>\S+)\s+(?P<value>\S+)[\s|]*$")


class DesktopError(RuntimeError):
    """The workbench's desktop couldn't be shown; the message says why and what to do."""


def vnc_password(text: str) -> str:
    """The VNC password in ``noca vm credentials``' answer, as JSON (a key naming VNC and a password, at any depth) or
    as its table (a row whose name does: ``VNC_PASSWORD  ...``); "" when there's none."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if data is not None:
        return _found(data, ())
    for line in text.splitlines():
        for pattern in (_ROW, _PAIR):
            match = pattern.match(line)
            if match is None:
                continue
            key = match.group("key").lower().replace("_", " ").replace("-", " ")
            if "vnc" in key and "pass" in key and "novnc" not in key.replace(" ", "") and match.group("value"):
                return match.group("value")
    return ""


def _found(value: Any, path: tuple[str, ...]) -> str:
    if isinstance(value, dict):
        for key, inner in value.items():
            found = _found(inner, (*path, str(key).lower()))
            if found:
                return found
        return ""
    if isinstance(value, list):
        for inner in value:
            found = _found(inner, path)
            if found:
                return found
        return ""
    if not path or not isinstance(value, str) or not value:
        return ""
    return value if "vnc" in " ".join(path) and "pass" in path[-1] and "novnc" not in path[-1] else ""


def _answers(url: str) -> bool:
    try:
        return net.request("GET", url, timeout=2).status == 200
    except net.NetError:
        return False


class Desktop:
    ready_seconds = 25.0

    def __init__(self, noca: Noca, logs: Path, *, port: Callable[[], int] = lambda: PORT,
                 popen: Callable[..., Any] = subprocess.Popen, answers: Callable[[str], bool] = _answers,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 address: Callable[[str], str] = lambda vm: "") -> None:
        self._address = address  # the VM's address now, from Multipass, to tell a moved VM from a refusal
        self.noca, self.logs = noca, Path(logs)
        self._port, self._popen, self._answers = port, popen, answers
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._child: Any = None
        self._vm = ""
        self._passwords: dict[str, str] = {}

    @property
    def port(self) -> int:
        return int(self._port())

    def page(self) -> str:
        return f"http://127.0.0.1:{self.port}/vnc.html"

    def open(self, vm: str, *, view_only: bool = True) -> dict[str, Any]:
        """The tunnel to ``vm``'s desktop up (started, or started again), and the link that shows it: watching only,
        or with the mouse and keyboard (``view_only`` False). Raises DesktopError saying why it couldn't."""
        with self._lock:
            if self._vm != vm or not self._answers(self.page()):
                self._start(vm)
            password = self._password(vm)
        fragment = {"autoconnect": "1", "resize": "scale", "reconnect": "1"}
        if password:
            fragment["password"] = password
        # The view-only choice is in the query, so changing it loads the page afresh; the password is in the fragment.
        url = f"{self.page()}?view_only={1 if view_only else 0}#{urlencode(fragment, quote_via=quote)}"
        return {"url": url, "signed_in": bool(password), "port": self.port, "vm": vm}

    def stop(self) -> None:
        """The tunnel closed (the core is stopping, or the workbench was)."""
        child, self._child, self._vm = self._child, None, ""
        if child is None or child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()

    def _start(self, vm: str) -> None:
        self.stop()
        self.logs.mkdir(parents=True, exist_ok=True)
        logged = self.logs / "desktop-tunnel.log"
        marker = f"--- the tunnel to {vm}, started {time.strftime('%Y-%m-%d %H:%M:%S')}"
        with logged.open("ab") as output:
            output.write(f"{marker}\n".encode())
            output.flush()
            self._child = self._popen([self.noca.binary, "vm", "tunnel", vm, "--local-port", str(self.port)],
                                      stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                      env=environment(self.noca.env), start_new_session=True)
        self._vm = vm
        deadline = self._clock() + self.ready_seconds
        while self._clock() < deadline:
            if self._answers(self.page()):
                log.info("The workbench's desktop is on 127.0.0.1:%s.", self.port)
                return
            if self._child.poll() is not None:
                break
            self._sleep(0.25)
        written = logged.read_text(errors="replace").split(marker)[-1]  # only this attempt's lines
        lines = [line.strip() for line in written.splitlines() if line.strip()]
        self.stop()
        why = lines[-1] if lines else "noca vm tunnel gave no answer"
        raise DesktopError(f"The workbench's desktop didn't open: {why[:300]}.{self._hint(vm, why)} The tunnel's log "
                           f"is {logged}.")

    def _hint(self, vm: str, why: str) -> str:
        """What to do about the tunnel's error, where it's one Qwen knows."""
        lowered = why.lower()
        if "address already in use" in lowered or "bind" in lowered:
            return f" Port {self.port} may be in use: set noca.desktop_port in qwen.yaml to a free one."
        if "no route to host" not in lowered:
            return ""
        tried = re.search(r"@?(\d{1,3}(?:\.\d{1,3}){3})", why)
        try:
            now = self._address(vm)
        except Exception:
            now = ""
        if tried and now and tried.group(1) != now:
            return (f" NOCA still has the workbench at {tried.group(1)}, but Multipass has it at {now} now; "
                    "docs/HANDOFF.md says how to register it with NOCA again.")
        return (" macOS is keeping Qwen off the local network, where its workbench is: allow Qwen in System "
                "Settings > Privacy & Security > Local Network, then try again (after each new build of the app, "
                "too).")

    def _password(self, vm: str) -> str:
        if self._passwords.get(vm):
            return self._passwords[vm]
        for args in (("vm", "credentials", vm, "--output", "json"), ("vm", "credentials", vm)):
            try:
                done = self.noca.call(*args, timeout=30)
            except NocaError:
                continue
            found = vnc_password(done.out)
            if found:
                self._passwords[vm] = found
                return found
        return ""
