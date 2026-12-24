"""One llama-server per model core, started and stopped by the scheduler (ported from the old project's
``core/localmodel.py``, decision 129 there, with a fallback for flags a build rejects).

Guarantees:
- Only 127.0.0.1, always (``--host`` is in every command, catalog.py).
- Ready means ``GET /health`` answers 200 (it answers 503 while the model loads).
- A server that exits within ``early_exit`` seconds with an "invalid argument" complaint is started again without
  the next optional flag group ("speed" first, then "saver"), and the doctor names what was dropped: a new llama.cpp
  build that renamed a flag costs a little speed or memory, never the whole core.
- ``stop`` sends SIGTERM, waits up to 15 seconds, then kills. A server it started before a crash is found again by
  its PID file (checked against the process's command line) and stopped like its own.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..util import net
from ..util.fsutil import PRIVATE, read_json, write_json
from ..util.procs import which
from .catalog import Spec

log = logging.getLogger(__name__)

FLAG_COMPLAINTS = ("invalid argument", "unknown argument", "unrecognized", "error: unknown option")
DROP_ORDER = ("speed", "saver")


class ServerError(RuntimeError):
    """The model's server couldn't be started or didn't become ready; the message says where to look."""


def _identify(pid: int) -> str:
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


class LlamaServer:
    early_exit = 20.0

    def __init__(self, spec: Spec, logs: Path, pid_file: Path, *, binary: str | None = None,
                 popen: Callable[..., Any] = subprocess.Popen, identify: Callable[[int], str] = _identify,
                 health: Callable[[str], int | None] | None = None) -> None:
        self.spec = spec
        self.binary = binary or which("llama-server") or "llama-server"
        self._logs, self._pid_file = Path(logs), Path(pid_file)
        self._popen, self._identify = popen, identify
        self._health = health or _health
        self._process: Any = None
        self._adopted: int | None = None
        self._without: set[str] = set()
        self._lock = threading.RLock()
        self.problem = ""
        self.dropped: list[str] = []
        self._adopt()

    @property
    def log_file(self) -> Path:
        return self._logs / f"model-{self.spec.role}.log"

    @property
    def pid(self) -> int | None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return int(self._process.pid)
            return self._adopted

    def running(self) -> bool:
        with self._lock:
            if self._process is not None:
                if self._process.poll() is None:
                    return True
                self._process = None
                self._pid_file.unlink(missing_ok=True)
            if self._adopted is not None:
                if self._ours(self._adopted):
                    return True
                self._adopted = None
                self._pid_file.unlink(missing_ok=True)
            return False

    def start(self, ready_timeout: float = 300.0) -> None:
        """Start the server and wait until it's ready; raises ``ServerError`` with a plain reason."""
        with self._lock:
            if self.running() and self._health(self.spec.url) == 200:
                return
            while True:
                began = time.monotonic()
                self._launch()
                outcome = self._wait(ready_timeout)
                if outcome == "ready":
                    self.problem = ""
                    return
                if outcome == "exited" and time.monotonic() - began < self.early_exit and self._flag_complaint():
                    group = next((g for g in DROP_ORDER if g in self.spec.optional and g not in self._without), None)
                    if group is not None:
                        self._without.add(group)
                        self.dropped.append(group)
                        log.warning("llama-server rejected the %s flags for the %s; starting it without them.",
                                    group, self.spec.role)
                        continue
                self.stop()
                self.problem = (f"The {self.spec.title} didn't start ({'it stopped' if outcome == 'exited' else 'it '
                                'took too long'}); its log is {self.log_file}.")
                raise ServerError(self.problem)

    def stop(self) -> None:
        with self._lock:
            process, self._process = self._process, None
            adopted, self._adopted = self._adopted, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
        elif adopted is not None:
            self._end(adopted)
        self._pid_file.unlink(missing_ok=True)

    # Inside ---------------------------------------------------------------------------------------------------------
    def _launch(self) -> None:
        try:
            command = self.spec.command(self.binary, without=frozenset(self._without))
        except FileNotFoundError as exc:
            self.problem = str(exc)
            raise ServerError(self.problem) from None
        self._logs.mkdir(parents=True, exist_ok=True)
        self._mark = self.log_file.stat().st_size if self.log_file.exists() else 0
        try:
            with open(self.log_file, "ab") as out:
                self._process = self._popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except OSError as exc:
            self.problem = f"llama-server couldn't start ({exc}); run the installer again or `brew install llama.cpp`."
            raise ServerError(self.problem) from None
        write_json(self._pid_file, {"pid": self._process.pid, "port": self.spec.port}, mode=PRIVATE)
        log.info("Started the %s (process %s) on port %s.", self.spec.title, self._process.pid, self.spec.port)

    def _wait(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                return "exited"
            if self._health(self.spec.url) == 200:
                return "ready"
            time.sleep(0.25)
        return "timeout"

    def _flag_complaint(self) -> bool:
        try:
            with open(self.log_file, "rb") as handle:
                handle.seek(getattr(self, "_mark", 0))
                text = handle.read(200_000).decode("utf-8", "replace").lower()
        except OSError:
            return False
        return any(complaint in text for complaint in FLAG_COMPLAINTS)

    def _end(self, pid: int) -> None:
        for sig, wait in ((signal.SIGTERM, 15.0), (signal.SIGKILL, 5.0)):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if not self._ours(pid):
                    return
                time.sleep(0.1)

    def _ours(self, pid: int) -> bool:
        line = self._identify(pid)
        return bool(line) and "llama-server" in line and f"--port {self.spec.port}" in line

    def _adopt(self) -> None:
        data = read_json(self._pid_file, None)
        pid = data.get("pid") if isinstance(data, dict) else None
        if isinstance(pid, int) and data.get("port") == self.spec.port and self._ours(pid):
            self._adopted = pid
        else:
            self._pid_file.unlink(missing_ok=True)


def _health(base: str) -> int | None:
    try:
        return net.request("GET", f"{base}/health", timeout=2).status
    except net.NetError:
        return None
