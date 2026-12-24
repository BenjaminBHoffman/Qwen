"""The process behind each model core: Splash first, llama.cpp if Splash can't run it (decisions 3 and 20).

Guarantees:
- Only 127.0.0.1, always (both engines' commands bind it; catalog.py).
- Ready means the engine answers 200 on ``/health`` or ``/v1/models``.
- A process that exits within ``early_exit`` seconds complaining about an argument is started again without its
  next optional flag group, and the doctor names what was dropped: a renamed flag costs speed or memory, not the
  core.
- ``EngineServer`` tries Splash, then llama.cpp, and remembers for this run of the core an engine that failed, so a
  Mac that can't run Splash (older than macOS 26.4, or M1/M2) pays the failed start once.
- ``stop`` sends SIGTERM, waits up to 15 seconds, then kills. A process started before a crash is found again by its
  PID file (checked against its command line) and stopped like its own.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..util import net
from ..util.fsutil import PRIVATE, read_json, write_json
from ..util.procs import which
from .catalog import Spec

log = logging.getLogger(__name__)

FLAG_COMPLAINTS = ("invalid argument", "unknown argument", "unrecognized", "error: unknown option",
                   "unknown option", "unexpected argument")
LLAMA_DROP_ORDER = ("speed", "saver")
SPLASH_DROP_ORDER = ("context", "idle", "text")


class ServerError(RuntimeError):
    """The model's server couldn't be started or didn't become ready; the message says where to look."""


def _identify(pid: int) -> str:
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def _health(base: str) -> int | None:
    for path in ("/health", "/v1/models"):
        try:
            status = net.request("GET", f"{base}{path}", timeout=2).status
        except net.NetError:
            return None
        if status == 200:
            return 200
    return status


class Process:
    """One supervised model server; ``command(without)`` builds its argument list."""

    early_exit = 20.0

    def __init__(self, spec: Spec, *, engine: str, binary: str, command: Callable[..., list[str]],
                 drop_order: Sequence[str], logs: Path, pid_file: Path, popen: Callable[..., Any] = subprocess.Popen,
                 identify: Callable[[int], str] = _identify, health: Callable[[str], int | None] | None = None
                 ) -> None:
        self.spec, self.engine, self.binary = spec, engine, binary
        self._command, self._drop_order = command, tuple(drop_order)
        self._logs, self._pid_file = Path(logs), Path(pid_file)
        self._popen, self._identify, self._health = popen, identify, health or _health
        self._process: Any = None
        self._adopted: int | None = None
        self._without: set[str] = set()
        self._lock = threading.RLock()
        self._mark = 0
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

    def start(self, ready_timeout: float = 600.0) -> None:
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
                    group = next((g for g in self._drop_order if g not in self._without and self._has(g)), None)
                    if group is not None:
                        self._without.add(group)
                        self.dropped.append(group)
                        log.warning("%s rejected the %s flags for the %s; starting it without them.", self.engine,
                                    group, self.spec.role)
                        continue
                self.stop()
                why = "it stopped" if outcome == "exited" else "it took too long"
                self.problem = (f"The {self.spec.title} didn't start on {self.engine} ({why}); "
                                f"its log is {self.log_file}.")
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

    # Inside -------------------------------------------------------------------------------------------------------
    def _has(self, group: str) -> bool:
        return self._command(self.binary, without=frozenset(self._without)) != \
            self._command(self.binary, without=frozenset(self._without | {group}))

    def _launch(self) -> None:
        try:
            command = self._command(self.binary, without=frozenset(self._without))
        except FileNotFoundError as exc:
            self.problem = str(exc)
            raise ServerError(self.problem) from None
        self._logs.mkdir(parents=True, exist_ok=True)
        self._mark = self.log_file.stat().st_size if self.log_file.exists() else 0
        try:
            with open(self.log_file, "ab") as out:
                self._process = self._popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except OSError as exc:
            self.problem = f"{self.engine} couldn't start ({exc}); run the installer again."
            raise ServerError(self.problem) from None
        write_json(self._pid_file, {"pid": self._process.pid, "port": self.spec.port, "engine": self.engine},
                   mode=PRIVATE)
        log.info("Started the %s on %s (process %s, port %s).", self.spec.title, self.engine, self._process.pid,
                 self.spec.port)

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
                handle.seek(self._mark)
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
        name = Path(self.binary).name
        return bool(line) and name in line and f"--port {self.spec.port}" in line

    def _adopt(self) -> None:
        data = read_json(self._pid_file, None)
        pid = data.get("pid") if isinstance(data, dict) else None
        if isinstance(pid, int) and data.get("port") == self.spec.port and data.get("engine", self.engine) == \
                self.engine and self._ours(pid):
            self._adopted = pid
        elif isinstance(data, dict) and data.get("engine", self.engine) == self.engine:
            self._pid_file.unlink(missing_ok=True)


class LlamaServer(Process):
    def __init__(self, spec: Spec, logs: Path, pid_file: Path, *, binary: str | None = None, **options: Any) -> None:
        super().__init__(spec, engine="llama.cpp", binary=binary or which("llama-server") or "llama-server",
                         command=spec.llama_command, drop_order=LLAMA_DROP_ORDER, logs=logs, pid_file=pid_file,
                         **options)


class SplashServer(Process):
    def __init__(self, spec: Spec, logs: Path, pid_file: Path, *, binary: str | None = None, **options: Any) -> None:
        super().__init__(spec, engine="splash", binary=binary or which("splash") or "splash",
                         command=spec.splash_command, drop_order=SPLASH_DROP_ORDER, logs=logs, pid_file=pid_file,
                         **options)


class EngineServer:
    """A core served by the first engine that works: Splash, then llama.cpp (or only the one the settings name)."""

    def __init__(self, spec: Spec, logs: Path, data: Path, *, preference: str = "auto",
                 make: dict[str, Callable[[], Process]] | None = None) -> None:
        self.spec = spec
        pid_file = Path(data) / f"{spec.role}.pid"
        factories = make or {
            "splash": lambda: SplashServer(spec, logs, pid_file),
            "llama.cpp": lambda: LlamaServer(spec, logs, pid_file),
        }
        order = {"auto": ["splash", "llama.cpp"], "splash": ["splash"], "llama.cpp": ["llama.cpp"]}[preference]
        if preference == "auto" and which("splash") is None and make is None:
            order = ["llama.cpp"]
        self._order = [engine for engine in order if engine in factories]
        self._factories = factories
        self._processes: dict[str, Process] = {}
        self._failed: dict[str, str] = {}
        self._active: Process | None = None
        for engine in self._order:
            process = self._process(engine)
            if process.running():
                self._active = process
                break

    @property
    def engine(self) -> str:
        return self._active.engine if self._active is not None else (self._usable()[0] if self._usable() else "")

    @property
    def problem(self) -> str:
        if self._active is not None and self._active.problem:
            return self._active.problem
        notes = [f"{engine}: {why}" for engine, why in self._failed.items()]
        return "; ".join(notes) if not self._usable() else ""

    @property
    def dropped(self) -> list[str]:
        return list(self._active.dropped) if self._active is not None else []

    @property
    def fallbacks(self) -> dict[str, str]:
        return dict(self._failed)

    @property
    def pid(self) -> int | None:
        return self._active.pid if self._active is not None else None

    def running(self) -> bool:
        return self._active is not None and self._active.running()

    def start(self, ready_timeout: float = 600.0) -> None:
        if self.running():
            return
        for engine in self._usable():
            process = self._process(engine)
            try:
                process.start(ready_timeout)
            except ServerError as exc:
                self._failed[engine] = str(exc)
                log.warning("The %s couldn't run on %s; trying the next engine. %s", self.spec.title, engine, exc)
                continue
            self._active = process
            return
        raise ServerError(f"The {self.spec.title} couldn't start on any engine: " +
                          "; ".join(f"{engine}: {why}" for engine, why in self._failed.items()))

    def stop(self) -> None:
        if self._active is not None:
            self._active.stop()

    def _usable(self) -> list[str]:
        return [engine for engine in self._order if engine not in self._failed]

    def _process(self, engine: str) -> Process:
        if engine not in self._processes:
            self._processes[engine] = self._factories[engine]()
        return self._processes[engine]
