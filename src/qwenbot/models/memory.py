"""What the scheduler knows about memory: the Mac's pressure level, each server's resident size, and the largest
size each model has been seen to use (kept in ``data/observed-memory.json``).

Why learned sizes: the estimates in qwen.yaml come from published file sizes; the real footprint depends on the
build, the context, and whether the n-gram table stayed on the SSD. Taking the larger of the estimate and what was
measured means the scheduler only gets more careful with experience, never less.

``kern.memorystatus_vm_pressure_level`` is 1 (normal), 2 (warning), or 4 (critical) on macOS (a live check); on other
systems, or if it can't be read, pressure counts as normal.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ..util.fsutil import read_json, write_json
from ..util.procs import run

NORMAL, WARNING, CRITICAL = 1, 2, 4


def pressure() -> int:
    done = run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=3)
    try:
        return int(done.out.strip()) if done.ok else NORMAL
    except ValueError:
        return NORMAL


def resident_gb(pid: int) -> float | None:
    done = run(["ps", "-o", "rss=", "-p", str(pid)], timeout=3)
    try:
        return int(done.out.strip()) / (1024 * 1024) if done.ok and done.out.strip() else None
    except ValueError:
        return None


class Observed:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        data = read_json(path, {})
        self._sizes: dict[str, float] = {k: float(v) for k, v in data.items() if isinstance(v, int | float)}

    def get(self, role: str) -> float:
        with self._lock:
            return self._sizes.get(role, 0.0)

    def record(self, role: str, gb: float) -> None:
        with self._lock:
            if gb <= self._sizes.get(role, 0.0):
                return
            self._sizes[role] = round(gb, 2)
            write_json(self.path, self._sizes)
