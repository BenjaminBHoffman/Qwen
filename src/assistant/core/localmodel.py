"""The local model's server, started and stopped by Qwen's lifecycle (Q-LIFE1, Q-MOD2; decision 129).

Why: llama-server holds about 20 GB while Qwen4 is loaded. Run all day as a LaunchAgent, it holds that memory all
day; run by the lifecycle, it runs only while a state needs it, and macOS keeps its weights in the file cache after it
stops, so the next start is quick.

How: ``LlamaServer`` runs Homebrew's ``llama-server`` as a child of the voice server, with the flags the LaunchAgent
used, on 127.0.0.1 only, writing to ``logs/llama.log`` and ``logs/llama.err.log``. It's ready when ``GET /health``
answers 200; it answers 503 while the model loads (verified against llama.cpp's server README).

Guarantees:
- One at a time: ``start`` does nothing while the server runs. One that exits on its own is started again by the next
  ``start`` while the lifecycle wants it, at most three times in five minutes; then ``problem`` says where to look.
- Never someone else's: a server on the port that this module didn't start is ``external``: used, never stopped, and
  ``problem`` says how to hand it over. One that this module started before the voice server crashed is found again by
  its PID file, checked by its command line, and adopted.
- ``stop`` sends SIGTERM, waits up to 15 seconds, then kills. The server stays in the voice server's process group,
  so launchd stops both together.

Security assumptions: it listens on 127.0.0.1 only (``--host 127.0.0.1``), like every other server (NFR-2.1).
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import net
from .fsutil import PRIVATE, read_json, write_json

log = logging.getLogger(__name__)

MODEL = "unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS"
SLEEP_IDLE_SECONDS = 600
URL_ENV = "LOCAL_LLM_URL"
DEFAULT_URL = "http://127.0.0.1:8080/v1"
SEARCH_PATH = "/opt/homebrew/bin:/usr/local/bin"
RESTARTS, RESTART_WINDOW = 3, 300.0
HANDOVER = ("a llama-server that Qwen didn't start is answering on port {port} (usually the com.assistant.llama "
            "LaunchAgent from before the lifecycle), so Qwen uses it but can't stop it when it dozes; unload it with "
            "`launchctl bootout gui/$(id -u)/com.assistant.llama`, or set lifecycle.local_model: external.")


def flags(port: int = 8080, *, sleep_idle: bool = False) -> list[str]:
    """llama-server's flags: Qwen4 with its Engram table on the SSD, two parallel slots, on 127.0.0.1 only.

    ``--sleep-idle-seconds`` (free the model's memory after ten idle minutes) is only for a server something else
    runs, such as the LaunchAgent: the lifecycle stops a managed server itself, and a sleeping server's health couldn't
    be told from a loading one's. Don't combine it with MTP (``--spec-type draft-mtp``): llama.cpp can fail to reload
    an MTP model after sleeping.
    """
    found = ["-hf", MODEL, "--jinja", "-c", "32768", "-np", "2", "--reasoning-budget", "0",
             "--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU"]
    if sleep_idle:
        found += ["--sleep-idle-seconds", str(SLEEP_IDLE_SECONDS)]
    return [*found, "--host", "127.0.0.1", "--port", str(port)]


def local_port(environ: Mapping[str, str] = os.environ) -> int | None:
    """The port of the local model's URL when it's on this Mac, else ``None`` (then nothing here can run it)."""
    parts = urlsplit(environ.get(URL_ENV) or DEFAULT_URL)
    if not net.is_loopback(parts.hostname or ""):
        return None
    return parts.port or 8080


def find_llama_server() -> str | None:
    return shutil.which("llama-server") or shutil.which("llama-server", path=SEARCH_PATH)


def managed(logs: Path, pid_file: Path) -> LlamaServer | None:
    """The lifecycle's local model server, or ``None`` (logged) when llama-server or a local URL is missing."""
    port, binary = local_port(), find_llama_server()
    if port is None:
        log.warning("LOCAL_LLM_URL doesn't point at this Mac, so the lifecycle leaves the local model alone.")
        return None
    if binary is None:
        log.warning("llama-server isn't installed (`brew install llama.cpp`), so the lifecycle can't run the model.")
        return None
    return LlamaServer([binary, *flags(port)], port=port, logs=logs, pid_file=pid_file)


GLIMMER_PORT = 8081


def glimmer_flags(source: str, port: int = GLIMMER_PORT) -> list[str]:
    """Muse Glimmer 1.5 on llama-server (decision 138): its GGUF, as a file or a Hugging Face repo:quant; the chat
    template the GGUF carries (``--jinja``, which its reasoning and tool-call format need); one slot; 127.0.0.1 only."""
    path = Path(source).expanduser()
    model = ["-m", str(path)] if source.endswith(".gguf") or path.exists() else ["-hf", source]
    return [*model, "--jinja", "-c", "32768", "-np", "1", "--host", "127.0.0.1", "--port", str(port)]


def managed_glimmer(source: str, logs: Path, pid_file: Path) -> LlamaServer | None:
    """The planner model's server, started only when a plan needs it; ``None`` (logged) without llama-server."""
    binary = find_llama_server()
    if binary is None or not source.strip():
        log.warning("Glimmer is set up as the planner, but llama-server isn't installed (`brew install llama.cpp`).")
        return None
    return LlamaServer([binary, *glimmer_flags(source)], port=GLIMMER_PORT, logs=logs, pid_file=pid_file,
                       name="planner", log_name="glimmer")


def _identify(pid: int) -> str:
    """A live process's state and command line, or "" when it's gone or a zombie."""
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "stat=,command="], capture_output=True, text=True,
                              timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    line = done.stdout.strip()
    return "" if not line or line.startswith("Z") else line


class LlamaServer:
    """llama-server as a lifecycle resource: ``running``, ``start`` (doesn't wait), ``ready`` (waits), ``stop``."""

    name = "local"
    stop_on_close = True

    def __init__(self, command: Sequence[str], *, port: int, logs: Path, pid_file: Path,
                 popen: Callable[..., Any] = subprocess.Popen, identify: Callable[[int], str] = _identify,
                 clock: Callable[[], float] = time.monotonic, name: str = "local", log_name: str = "llama") -> None:
        self.name = name
        self._log_name = log_name
        self.command = list(command)
        self.port = port
        self._logs = Path(logs)
        self._pid_file = Path(pid_file)
        self._popen = popen
        self._identify = identify
        self._clock = clock
        self._process: Any = None
        self._adopted: int | None = None
        self._starts: deque[float] = deque(maxlen=RESTARTS)
        self._lock = threading.RLock()
        self.external = False
        self.problem = ""
        self._adopt()

    @property
    def errors(self) -> Path:
        return self._logs / f"{self._log_name}.err.log"

    @property
    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/health"

    def running(self) -> bool:
        with self._lock:
            if self._process is not None:
                if self._process.poll() is None:
                    return True
                log.warning("llama-server exited with code %s; its log is %s.", self._process.returncode,
                            self.errors)
                self._process = None
                self._pid_file.unlink(missing_ok=True)
            elif self._adopted is not None:
                if self._ours(self._adopted):
                    return True
                self._adopted = None
                self._pid_file.unlink(missing_ok=True)
            self.external = self._status() is not None
            if self.external:
                self.problem = HANDOVER.format(port=self.port) if self.name == "local" else (
                    f"a server that Qwen didn't start is answering on port {self.port}, so Qwen uses it but can't stop "
                    "it when it's done.")
            elif self.problem.startswith(("a llama-server that", "a server that")):
                self.problem = ""
            return self.external

    def start(self) -> None:
        with self._lock:
            if self.running():
                return
            now = self._clock()
            if len([moment for moment in self._starts if now - moment < RESTART_WINDOW]) >= RESTARTS:
                self.problem = (f"llama-server stopped {RESTARTS} times in {RESTART_WINDOW / 60:.0f} minutes, so Qwen "
                                f"stopped starting it; see {self.errors}, then restart the voice "
                                "server.")
                return
            self._logs.mkdir(parents=True, exist_ok=True)
            try:
                with open(self._logs / f"{self._log_name}.log", "ab") as out, open(self.errors, "ab") as err:
                    self._process = self._popen(self.command, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            except OSError as exc:
                self.problem = f"llama-server couldn't start ({exc}); run `brew install llama.cpp`."
                log.warning("%s", self.problem)
                return
            self._starts.append(now)
            self.problem = ""
            write_json(self._pid_file, {"pid": self._process.pid, "port": self.port}, mode=PRIVATE)
            log.info("Started llama-server (process %s) on port %s.", self._process.pid, self.port)

    def ready(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self._status() == 200:
                return True
            with self._lock:
                alive = (self._process is not None and self._process.poll() is None) or self._adopted is not None
                waiting = alive or self.external
            if not waiting or time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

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
        return self.command[0] in self._identify(pid)

    def _adopt(self) -> None:
        data = read_json(self._pid_file, None)
        pid = data.get("pid") if isinstance(data, dict) else None
        if isinstance(pid, int) and data.get("port") == self.port and self._ours(pid):
            self._adopted = pid
            log.info("Found the llama-server Qwen started earlier (process %s); using it.", pid)
        else:
            self._pid_file.unlink(missing_ok=True)

    def _status(self) -> int | None:
        try:
            return net.request("GET", self.health_url, timeout=2).status
        except net.NetError:
            return None
