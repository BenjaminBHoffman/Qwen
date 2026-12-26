"""Power on the Mac: whether it runs on battery, and an assertion that keeps it awake while work runs.

Why: background work (a job run, a report) shouldn't be cut short by the Mac idle-sleeping, and project work rests
only when the battery runs low: on battery below ``lifecycle.battery_floor_percent`` (20), decision 63.

Interfaces (from the macOS manual pages, and a live check in docs/HANDOFF.md): ``pmset -g batt`` starts with "Now
drawing from 'AC Power'" (or 'Battery Power', or 'UPS Power'); ``caffeinate -i -w PID`` holds an assertion against idle
sleep until the process PID exits.

Guarantees:
- ``on_battery`` is True only when pmset says 'Battery Power', False on AC or UPS, and None when it can't tell (not a
  Mac, or pmset failed); callers treat None as power, so a desktop or a test machine never waits.
- ``PowerAssertion`` holds at most one ``caffeinate -i -w <this process>``. It can't outlive this process, even after a
  crash, because caffeinate watches the PID. Without caffeinate it says so once in the log and holds nothing.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)
_SOURCE = re.compile(r"Now drawing from '([^']+)'")


_PERCENT = re.compile(r"(\d{1,3})%")


def battery(run: Callable[..., Any] = subprocess.run) -> tuple[bool | None, int | None]:
    """Whether the Mac runs on battery (None when it can't tell), and its charge in percent (None when pmset gives
    none, as on a Mac without a battery). From the line under "Now drawing from", like
    " -InternalBattery-0 (id=...)\t85%; discharging; 4:12 remaining present: true"."""
    try:
        done = run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, None
    text = str(done.stdout or "")
    source, charge = _SOURCE.search(text), _PERCENT.search(text)
    return (None if source is None else source.group(1) == "Battery Power",
            None if charge is None else max(0, min(100, int(charge.group(1)))))


def low_battery(floor: int, run: Callable[..., Any] = subprocess.run) -> tuple[bool, int | None]:
    """Whether project work should rest now: on battery, with the charge below ``floor`` percent (0 never rests,
    100 rests whenever on battery); and the charge. Charging, a desktop, or a charge pmset doesn't give never
    rests (bar 100), so a reading that fails doesn't stop the work."""
    draining, charge = battery(run)
    if not draining or floor <= 0:
        return False, charge
    if floor >= 100:
        return True, charge
    return (charge is not None and charge < floor), charge


def on_battery(run: Callable[..., Any] = subprocess.run) -> bool | None:
    """True on battery, False on power, None when it can't tell."""
    try:
        done = run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    found = _SOURCE.search(str(done.stdout or ""))
    return None if found is None else found.group(1) == "Battery Power"


class PowerAssertion:
    """Keeps the Mac from idle-sleeping while started: one caffeinate process, ended by ``stop``."""

    name = "power"
    external = False
    stop_on_close = True

    def __init__(self, command: Sequence[str] | None = None, *, popen: Callable[..., Any] = subprocess.Popen) -> None:
        self._command = list(command) if command is not None else None
        self._popen = popen
        self._process: Any = None
        self._lock = threading.Lock()
        self._warned = False
        self.problem = ""

    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return
            argv = self._argv()
            if argv is None:
                return
            try:
                self._process = self._popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL)
            except OSError as exc:
                self.problem = f"caffeinate couldn't start ({exc}), so the Mac may sleep during background work."
                log.warning("%s", self.problem)

    def ready(self, timeout: float) -> bool:
        return True

    def stop(self) -> None:
        with self._lock:
            process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)

    def _argv(self) -> list[str] | None:
        if self._command is not None:
            return self._command
        binary = shutil.which("caffeinate")
        if binary is None:
            if not self._warned:
                self.problem = "caffeinate isn't on this Mac's PATH, so nothing keeps it awake during background work."
                log.warning("%s", self.problem)
                self._warned = True
            return None
        return [binary, "-i", "-w", str(os.getpid())]


@contextmanager
def held_awake(assertion: PowerAssertion | None = None) -> Iterator[None]:
    """Keep the Mac awake for the block: for work outside the voice server, such as a scheduled job run."""
    held = assertion or PowerAssertion()
    held.start()
    try:
        yield
    finally:
        held.stop()
