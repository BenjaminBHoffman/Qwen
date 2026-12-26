"""The machines Qwen works on (the Devices tab's second half): the workbench VM, where every project is built, and
your Mac, which Qwen touches only with your approval.

The workbench is a Multipass VM that ``noca vm create`` made (Ubuntu 24.04 with a desktop and NOCA's controllers).
Multipass commands used here (verified against Multipass's documentation; live checks in docs/HANDOFF.md):
``multipass info NAME --format json``, ``start``/``stop``, ``get``/``set local.NAME.cpus|memory|disk`` (set only
while stopped), ``exec NAME -- cmd``, and ``transfer NAME:path local``.

NOCA's services (the computer, browser, and terminal controllers) don't come back by themselves when the VM boots
(NOCA issue #126, seen live: a fresh clone said "NOCA services are not running"), and on this Mac they run as launchd
jobs that don't survive a restart or logout. So whenever Qwen starts the VM, and before each project run and each
approved Mac command, ``noca vm services start`` brings them up (it does nothing if they're already running).
"degraded" counts as up: it means desktop capture isn't available, and Qwen only uses the terminal.

Shutting the VM down asks the guest first (``sudo systemctl poweroff``): Multipass's own stop presses the virtual
power button, which the desktop's login screen can swallow (NOCA issue #187).

Delivering a project copies it out of the VM as one archive (git history included, dependencies such as
node_modules left behind) into a new folder under ``work.deliver_to``; an existing folder is never overwritten.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import shutil
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..util.fsutil import read_json, write_json
from ..util.procs import Done, run, which
from .cli import Noca, NocaError

log = logging.getLogger(__name__)

EXCLUDE = ("node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".pytest_cache")
UP = ("running", "degraded")  # NOCA's service states the terminal works in
GIB = 1024 ** 3
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?\s*$", re.IGNORECASE)
_UNIT = {"": 1, "K": 1024, "M": 1024 ** 2, "G": GIB, "T": 1024 ** 4}


# The coding tools (decisions 29 and 44). Ubuntu's own packages for the system, the build tools, Python, Java, Docker,
# and gh; but Node.js, Go, and Rust from their makers, since Ubuntu 24.04's are too old for today's projects (Node 18
# is past its end of life; Rust 1.75 can't build many crates): the newest Node LTS and Go release, each checked against
# its published SHA-256, and rustup's stable Rust for the user the coder runs as. Then uv and ruff for Python, a
# browser's system libraries for projects' end-to-end tests (Playwright fetches the browser itself, per project), and
# Docker usable without sudo.
TOOLCHAIN = ("git build-essential pkg-config libssl-dev ca-certificates curl wget unzip zip xz-utils jq ripgrep "
             "fd-find tree file tmux sqlite3 shellcheck python3 python3-dev python3-venv python3-pip pipx "
             "default-jdk-headless maven docker.io docker-compose-v2 docker-buildx gh")
TOOLCHAIN_MARK = "/var/lib/qwen/toolchain-2"  # a new list gets a new number, so every workbench is equipped again
CODER = "ubuntu"  # the workbench's user, who NOCA's terminal service runs commands as
EQUIP = r"""set -euo pipefail
mark=@MARK@
if [ -f "$mark" ]; then echo already; exit 0; fi
export DEBIAN_FRONTEND=noninteractive
arch="$(dpkg --print-architecture)"  # arm64 on Apple silicon
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
apt-get update -q
apt-get install -y -q --no-install-recommends @TOOLS@
systemctl enable --now docker >/dev/null 2>&1 || true
usermod -aG docker @USER@ 2>/dev/null || true
git config --system init.defaultBranch main

# Node.js: the newest LTS release, checked against nodejs.org's SHA-256 list.
node_arch="$arch"; [ "$arch" = amd64 ] && node_arch=x64
node="$(curl -fsSL https://nodejs.org/dist/index.json | jq -r '[.[] | select(.lts != false)][0].version')"
file="node-$node-linux-$node_arch.tar.xz"
curl -fsSL -o "$work/$file" "https://nodejs.org/dist/$node/$file"
curl -fsSL "https://nodejs.org/dist/$node/SHASUMS256.txt" | grep "  $file\$" | (cd "$work" && sha256sum -c --quiet -)
tar -xJf "$work/$file" -C /usr/local --strip-components=1 --no-same-owner \
  --exclude=CHANGELOG.md --exclude=README.md --exclude=LICENSE
if command -v corepack >/dev/null; then corepack enable; else npm install -g --silent pnpm yarn; fi

# Go: the newest stable release, checked against go.dev's SHA-256.
read -r go_file go_sum < <(curl -fsSL 'https://go.dev/dl/?mode=json' | jq -r --arg a "$arch" \
  '[.[] | select(.stable)][0].files[] | select(.os == "linux" and .arch == $a and .kind == "archive")
   | "\(.filename) \(.sha256)"')
curl -fsSL -o "$work/$go_file" "https://go.dev/dl/$go_file"
echo "$go_sum  $work/$go_file" | sha256sum -c --quiet -
rm -rf /usr/local/go && tar -xzf "$work/$go_file" -C /usr/local
ln -sf /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/
sudo -u @USER@ -H /usr/local/bin/go env -w GOTOOLCHAIN=auto  # a project asking for a newer Go fetches it

# Rust: rustup's stable toolchain, for the user the coder runs as, on everyone's PATH.
sudo -u @USER@ -H sh -c 'curl --proto "=https" --tlsv1.2 -fsSL https://sh.rustup.rs |
  sh -s -- -y -q --no-modify-path --profile minimal --default-toolchain stable -c rustfmt -c clippy'
for tool in cargo rustc rustup rustfmt rustdoc cargo-clippy clippy-driver cargo-fmt; do
  if [ -e "/home/@USER@/.cargo/bin/$tool" ]; then ln -sf "/home/@USER@/.cargo/bin/$tool" /usr/local/bin/; fi
done

# Python: uv and ruff, for every project.
for tool in uv ruff; do
  PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin pipx install --force "$tool" >/dev/null
done

# A browser's system libraries, for end-to-end tests (Playwright downloads its browser per project).
npx -y playwright@latest install-deps chromium >/dev/null 2>&1 || echo "note: the browser libraries didn't install"

mkdir -p "$(dirname "$mark")" && date -u > "$mark"
echo installed""".replace("@MARK@", TOOLCHAIN_MARK).replace("@TOOLS@", TOOLCHAIN).replace("@USER@", CODER)
# Run after every equip, installed or not: Docker running, the coder in its group, and "stale" when one of NOCA's
# services (ports 8000-8002) began before the coder joined the group. Found live: the tools were there, yet Docker
# failed for the coder; a running process keeps the groups it began with, so those services must start again.
REPAIR = r"""systemctl is-active --quiet docker || { systemctl enable --now docker >/dev/null 2>&1 && echo started; }
id -nG @USER@ | tr ' ' '\n' | grep -qx docker || { usermod -aG docker @USER@ && echo stale; }
gid="$(getent group docker | cut -d: -f3)"
for port in 8000 8001 8002; do
  pid="$(ss -ltnpH "sport = :$port" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)"
  if [ -n "$gid" ] && [ -n "$pid" ] && ! grep '^Groups:' "/proc/$pid/status" | grep -qw "$gid"; then echo stale; fi
done
echo checked""".replace("@USER@", CODER)


class TargetError(RuntimeError):
    """A target that can't do what was asked; the message says what to do."""


class Targets:
    def __init__(self, settings: Callable[[], Any], state_file: Path, *, runner: Callable[..., Done] = run,
                 noca: Noca | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._settings, self.state_file, self._run = settings, state_file, runner
        self._noca, self._sleep, self._clock = noca, sleep, clock
        self._docker = threading.Lock()

    @property
    def noca(self) -> Noca:
        if self._noca is None:
            self._noca = Noca()
        return self._noca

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
        addresses = [str(ip) for ip in info.get("ipv4") or [] if ip]
        return {"state": str(info.get("state") or "unknown").lower(), "cpus": info.get("cpu_count"),
                "release": info.get("image_release") or info.get("release") or "",
                "mounts": info.get("mounts") or {}, "address": addresses[0] if addresses else ""}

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
        """The Devices tab's Start: the VM running, with NOCA's services up."""
        self.ready(self._workbench(target))

    def stop(self, target: str) -> None:
        if not self.power_off(self._workbench(target)):
            raise TargetError("The workbench didn't shut down within a few minutes; try Stop again.")

    def workbench(self, target: str = "workbench") -> str:
        """The workbench VM's name, for ``target`` "workbench"; raises TargetError when there's none."""
        return self._workbench(target)

    def _workbench(self, target: str) -> str:
        if target != "workbench":
            raise TargetError("Only the workbench VM can be started and stopped from here.")
        name = self._settings().noca.workbench_vm
        if not name:
            raise TargetError("There's no workbench yet; run `qwenbot noca setup`.")
        return name

    # The workbench's coding tools (decision 29) ------------------------------------------------------------------
    def equipped(self, name: str) -> bool:
        return self.multipass("exec", name, "--", "test", "-f", TOOLCHAIN_MARK, timeout=60).ok

    def equip(self, name: str) -> str:
        """Install the coding tools in the workbench, once (as root, through Multipass): "installed", or "already
        there" when this version's marker is present. After an install, NOCA's services start again, so the terminal
        the coder uses is in the docker group it was just added to (a process keeps the groups it began with)."""
        done = self.multipass("exec", name, "--", "sudo", "bash", "-c", EQUIP, timeout=2400)
        if not done.ok:
            raise TargetError(f"The workbench's coding tools didn't install: {done.last_line()}")
        installed = "already" not in done.out.split()
        repair = self.multipass("exec", name, "--", "sudo", "bash", "-c", REPAIR, timeout=120)
        stale = repair.ok and "stale" in repair.out.split()
        if installed or stale:
            restarted = self.noca.call("vm", "services", "restart", name, timeout=600, check=False)
            if not restarted.ok:
                log.warning("NOCA's services on %s didn't restart (%s); Docker needs sudo until they do.", name,
                            restarted.last_line())
        if not installed:
            return "already there; Docker set right for the coder" if stale else "already there"
        return "installed"

    # Ready ------------------------------------------------------------------------------------------------------
    def docker_ready(self) -> None:
        """Colima running, since NOCA's gateway and sandboxes run on its Docker; started if it isn't. Homebrew's login
        service for it can fail (launchctl's error 5, seen live), so Qwen starts it itself, after a restart too."""
        colima = which("colima") or "colima"
        with self._docker:
            if self._run([colima, "status"], timeout=30).ok:
                return
            log.info("Starting Colima for NOCA's sandboxes.")
            started = self._run([colima, "start"], timeout=600)
            if not started.ok and not self._run([colima, "status"], timeout=30).ok:
                raise TargetError(f"Colima (Docker for NOCA's sandboxes) didn't start: {started.last_line()}")

    def boot(self, name: str) -> None:
        """The VM running (its desktop and noVNC come up with it); raises ``TargetError`` when it won't start."""
        if self.vm_info(name).get("state") != "running":
            done = self.multipass("start", name, timeout=600)
            if not done.ok:
                raise TargetError(f"The workbench {name} didn't start: {done.last_line()}")

    def ready(self, name: str, *, vm: bool = True) -> None:
        """``name`` running (when it's a VM) with NOCA's services up; raises ``TargetError`` saying what isn't."""
        self.docker_ready()
        if vm:
            self.boot(name)
        try:
            self.noca.services_start(name)
        except NocaError as exc:
            state = self.noca.services_state(name)
            if state not in UP:
                error = TargetError(f"NOCA's services on {name} didn't start ({state or 'state unknown'}): {exc}")
                for note in getattr(exc, "__notes__", ()):
                    error.add_note(note)
                raise error from exc
            log.warning("NOCA's services on %s are %s, though starting them said: %s", name, state, exc)

    # Size -------------------------------------------------------------------------------------------------------
    def size(self, name: str) -> dict[str, int | None]:
        """What Multipass has given ``name``: CPUs, and memory and disk in bytes (None where it didn't say)."""
        found: dict[str, int | None] = {}
        for key in ("cpus", "memory", "disk"):
            done = self.multipass("get", f"local.{name}.{key}", timeout=30)
            text = done.out.strip() if done.ok else ""
            found[key] = (int(text) if text.isdigit() else None) if key == "cpus" else _bytes(text)
        return found

    def resize(self, name: str, *, cpus: int, memory_gb: int, disk_gb: int) -> list[str]:
        """Give the workbench at least this much room to build, never less than NOCA gave it, and leave it running
        with NOCA's services up. A resize stops the VM (Multipass changes size only then), so a VM that's already
        big enough isn't touched. Returns notes on what couldn't be resized; raises ``TargetError`` if the VM or
        its services won't come up."""
        have = self.size(name)
        wanted = {"cpus": (cpus, str(cpus)), "memory": (memory_gb * GIB, f"{memory_gb}G"),
                  "disk": (disk_gb * GIB, f"{disk_gb}G")}
        short = [(key, value) for key, (amount, value) in wanted.items()
                 if have.get(key) is None or (have[key] or 0) < amount * 0.99]
        notes: list[str] = []
        if short and self.power_off(name):
            for key, value in short:
                done = self.multipass("set", f"local.{name}.{key}={value}", timeout=60)
                if not done.ok:
                    notes.append(f"its {key} couldn't be set to {value} ({done.last_line()})")
        elif short:
            notes.append("it didn't shut down to be resized, so it keeps the size NOCA gave it")
        self.ready(name)
        return notes

    def power_off(self, name: str) -> bool:
        """Shut ``name`` down cleanly; True once it's stopped. The guest is asked first; Multipass's own stop
        presses the virtual power button, which the login screen can swallow (NOCA #187)."""
        if self.vm_info(name).get("state") == "stopped":
            return True
        self.multipass("exec", name, "--", "sudo", "systemctl", "poweroff", timeout=60)  # its SSH session ends too
        if self._wait_for(name, "stopped", 90):
            return True
        self.multipass("stop", name, timeout=180)
        return self._wait_for(name, "stopped", 30)

    def _wait_for(self, name: str, state: str, seconds: float) -> bool:
        deadline = self._clock() + seconds
        while self.vm_info(name).get("state") != state:
            if self._clock() >= deadline:
                return False
            self._sleep(3)
        return True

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


def _bytes(text: str) -> int | None:
    """A size as Multipass writes it (``4.0GiB``, ``40G``, ``4294967296``) in bytes; None if it isn't one."""
    match = _SIZE.match(text or "")
    return int(float(match.group(1)) * _UNIT[match.group(2).upper()]) if match else None


def _free(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 1000):
        candidate = path.with_name(f"{path.name}-{n}")
        if not candidate.exists():
            return candidate
    raise TargetError(f"Too many copies of {path.name} already; tidy {path.parent} first.")
