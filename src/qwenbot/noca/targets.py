"""The machines Qwen works on (the Devices tab's second half): the workbench VM, where every project is built, and
your Mac, which Qwen touches only with your approval.

The workbench is a Multipass VM that ``noca vm create`` made (Ubuntu 24.04 with a desktop and NOCA's controllers).
Multipass commands used here (verified against Multipass's documentation; live checks in docs/HANDOFF.md):
``multipass info NAME --format json``, ``start``/``stop``, ``set local.NAME.cpus|memory|disk=...`` while stopped,
``exec NAME -- cmd``, and ``transfer NAME:path local``.

Delivering a project copies it out of the VM as one archive (git history included, dependencies such as
node_modules left behind) into a new folder under ``work.deliver_to``; an existing folder is never overwritten.
"""

from __future__ import annotations

import json
import logging
import shlex
import shutil
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..util.fsutil import read_json, write_json
from ..util.procs import Done, run, which

log = logging.getLogger(__name__)

EXCLUDE = ("node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".pytest_cache")


class TargetError(RuntimeError):
    """A target that can't do what was asked; the message says what to do."""


class Targets:
    def __init__(self, settings: Callable[[], Any], state_file: Path, *, runner: Callable[..., Done] = run) -> None:
        self._settings, self.state_file, self._run = settings, state_file, runner

    @property
    def state(self) -> dict[str, Any]:
        return read_json(self.state_file, {})

    def remember(self, **values: Any) -> None:
        write_json(self.state_file, {**self.state, **values})

    def multipass(self, *args: str, timeout: float = 300) -> Done:
        return self._run([which("multipass") or "multipass", *args], timeout=timeout)

    def vm_info(self, name: str) -> dict[str, Any]:
        done = self.multipass("info", name, "--format", "json", timeout=30)
        if not done.ok:
            return {"state": "missing" if "does not exist" in done.err.lower() else "unknown",
                    "problem": done.last_line()}
        try:
            info = (json.loads(done.out).get("info") or {}).get(name) or {}
        except ValueError:
            return {"state": "unknown", "problem": "Multipass's answer couldn't be read."}
        return {"state": str(info.get("state") or "unknown").lower(), "cpus": info.get("cpu_count"),
                "release": info.get("image_release") or info.get("release") or "",
                "mounts": info.get("mounts") or {}}

    def list(self) -> list[dict[str, Any]]:
        settings = self._settings()
        found = []
        vm = settings.noca.workbench_vm
        if vm:
            info = self.vm_info(vm)
            found.append({"id": "workbench", "kind": "workbench", "name": f"Workbench VM ({vm})", **info,
                          "desktop_url": self.state.get("desktop_url", ""), "approval": "none needed",
                          "detail": f"{settings.noca.vm_cpus} CPUs, {settings.noca.vm_memory_gb} GB, "
                                    f"{settings.noca.vm_disk_gb} GB disk; every project is built here"})
            if info.get("mounts"):
                found[-1]["problem"] = ("The workbench has folders from your Mac mounted into it, which breaks its "
                                        "isolation; remove them with `multipass umount`.")
        else:
            found.append({"id": "workbench", "kind": "workbench", "name": "Workbench VM", "state": "not set up",
                          "detail": "Run the installer again to create it.", "approval": "none needed"})
        mac = settings.noca.mac_target
        approval = "asks every time" if settings.noca.mac_approval == "each_time" else "asks once per project"
        found.append({"id": "mac", "kind": "mac", "name": "This Mac", "state": "ready" if mac else "not set up",
                      "detail": "Qwen copies finished projects here and runs commands here only with your okay",
                      "approval": approval})
        return found

    def start(self, target: str) -> None:
        if target != "workbench":
            raise TargetError("Only the workbench VM can be started and stopped from here.")
        name = self._settings().noca.workbench_vm
        done = self.multipass("start", name, timeout=600)
        if not done.ok:
            raise TargetError(f"The workbench didn't start: {done.last_line()}")

    def stop(self, target: str) -> None:
        if target != "workbench":
            raise TargetError("Only the workbench VM can be started and stopped from here.")
        done = self.multipass("stop", self._settings().noca.workbench_vm, timeout=300)
        if not done.ok:
            raise TargetError(f"The workbench didn't stop: {done.last_line()}")

    def resize(self, name: str, *, cpus: int, memory_gb: int, disk_gb: int) -> None:
        """Give the workbench room to build (Multipass changes these only while the VM is stopped)."""
        self.multipass("stop", name, timeout=300)
        for key, value in (("cpus", str(cpus)), ("memory", f"{memory_gb}G"), ("disk", f"{disk_gb}G")):
            done = self.multipass("set", f"local.{name}.{key}={value}", timeout=60)
            if not done.ok:
                log.warning("Couldn't set the workbench's %s: %s", key, done.last_line())
        self.multipass("start", name, timeout=600)

    def deliver(self, vm: str, source: str, destination_root: Path, slug: str) -> Path:
        """Copy ``source`` (a folder in the VM) into a new folder under ``destination_root``; returns where."""
        destination_root.mkdir(parents=True, exist_ok=True)
        parent, name = source.rstrip("/").rsplit("/", 1)
        archive = f"/tmp/qwen-{slug}.tgz"
        excludes = " ".join(f"--exclude={shlex.quote(item)}" for item in EXCLUDE)
        packed = self.multipass("exec", vm, "--", "bash", "-lc",
                                f"tar -czf {shlex.quote(archive)} {excludes} -C {shlex.quote(parent)} "
                                f"{shlex.quote(name)}", timeout=900)
        if not packed.ok:
            raise TargetError(f"The project couldn't be packed in the workbench: {packed.last_line()}")
        with tempfile.TemporaryDirectory() as scratch:
            local = Path(scratch) / "project.tgz"
            moved = self.multipass("transfer", f"{vm}:{archive}", str(local), timeout=1800)
            if not moved.ok:
                raise TargetError(f"The project couldn't be copied out of the workbench: {moved.last_line()}")
            unpacked = Path(scratch) / "out"
            with tarfile.open(local) as bundle:
                bundle.extractall(unpacked, filter="data")
            target = _free(destination_root / slug)
            shutil.move(str(unpacked / name), target)
        self.multipass("exec", vm, "--", "rm", "-f", archive, timeout=60)
        return target


def _free(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 1000):
        candidate = path.with_name(f"{path.name}-{n}")
        if not candidate.exists():
            return candidate
    raise TargetError(f"Too many copies of {path.name} already; tidy {path.parent} first.")
