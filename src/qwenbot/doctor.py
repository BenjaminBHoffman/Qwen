"""``qwenbot doctor``: is everything Qwen needs here, set up, and running? Each line says what's wrong and the fix.

It only reads: nothing here installs, starts, or changes anything (the installer does that).
"""

from __future__ import annotations

import importlib.util
import json
import platform
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import settings as settings_module
from .home import Home
from .models import catalog
from .noca.cli import Noca
from .noca.targets import Targets
from .personas import PersonaError, Personas
from .util import net
from .util.procs import run, which
from .voice.wakeword import model_target


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    optional: bool = False


def checks(home: Home, *, runner: Callable[..., Any] = run) -> list[Check]:
    found: list[Check] = []
    try:
        settings = settings_module.load(home)
    except settings_module.SettingsError as exc:
        return [Check("settings", False, str(exc), "Fix qwen.yaml, or delete it to start from the defaults.")]

    def add(name: str, ok: bool, detail: str, fix: str = "", optional: bool = False) -> None:
        found.append(Check(name, ok, detail, fix, optional))

    # The Mac -------------------------------------------------------------------------------------------------------
    add("Apple silicon", platform.machine() == "arm64" and platform.system() == "Darwin",
        f"{platform.system()} {platform.machine()}", "Qwen needs a Mac with Apple silicon.")
    memory = runner(["sysctl", "-n", "hw.memsize"], timeout=5)
    gb = int(memory.out.strip()) / 1024 ** 3 if memory.ok and memory.out.strip().isdigit() else 0
    add("Memory", gb >= 60, f"{gb:.0f} GB; the models' budget is {settings.models.budget_gb:g} GB",
        "With less than 64 GB, lower models.budget_gb and expect more swapping between the cores.")
    free = shutil.disk_usage(home.root).free / 1024 ** 3 if home.root.exists() else 0
    add("Free disk", free >= 15, f"{free:.0f} GB free", "Free some space: projects and the VM grow.")

    # Models --------------------------------------------------------------------------------------------------------
    binary = which("llama-server")
    add("llama.cpp", binary is not None, binary or "llama-server not found",
        "Run the installer (brew install llama.cpp).")
    for role, spec in catalog.specs(settings, home).items():
        weights = spec.weights()
        add(spec.title, weights is not None, str(weights) if weights else f"no *{spec.quant}* file in {spec.folder}",
            f"Run `qwenbot models download {role}`.")
    add("Brain's vision projector", catalog.specs(settings, home)["brain"].projector() is not None,
        "needed for NOCA's screenshot tasks", "Run `qwenbot models download brain`.", optional=True)

    # Voice ---------------------------------------------------------------------------------------------------------
    for module, purpose in (("parakeet_mlx", "speech recognition"), ("mlx_audio", "speech and voice cloning"),
                            ("openwakeword", "the wake phrase"), ("sounddevice", "the wake listener")):
        add(f"{purpose[0].upper()}{purpose[1:]}", importlib.util.find_spec(module) is not None, module,
            "Run the installer again (it installs Qwen's Python packages).")
    add("ffmpeg", which("ffmpeg") is not None, "converts recorded audio", "Run the installer (brew install ffmpeg).")
    add("Wake phrase model", model_target(settings.wake_phrase, home) is not None,
        f"\"{settings.wake_phrase}\"", "Run `qwenbot wakeword train` (a few minutes).")
    try:
        persona = Personas(home).get(settings.persona)
        clip = persona.clip_path(home)
        add("Persona", clip is None or clip.exists(), f"{persona.name}" + (" with a voice clip" if clip else ""),
            "Its voice clip is missing; add one again in the Personas tab.")
    except PersonaError as exc:
        add("Persona", False, str(exc), "Choose a persona in the Personas tab.")

    # Containment ---------------------------------------------------------------------------------------------------
    noca = Noca(runner=runner)
    colima = runner([which("colima") or "colima", "status"], timeout=20)
    add("Colima (Docker for NOCA)", colima.ok, colima.last_line() or "running",
        "Run `colima start`." if which("colima") else "Run the installer (it installs Colima).")
    version = runner([noca.binary, "version"], timeout=15, env=noca.env)
    add("NOCA", version.ok, version.out.strip().splitlines()[0] if version.ok and version.out.strip() else
        version.last_line(), "Run the installer again.")
    if version.ok:
        router = runner([noca.binary, "router", "status"], timeout=15, env=noca.env)
        add("NOCA's model router", router.ok and "running" in router.out.lower(), router.last_line(),
            "Run `noca router start`, or `qwenbot noca setup`.")
    targets = Targets(lambda: settings, home.noca_state, runner=runner)
    for target in targets.list():
        ready = target["state"] in ("running", "ready")
        add(target["name"], ready and not target.get("problem"), target.get("problem") or target["state"],
            "Run `qwenbot noca setup`." if target["state"] == "not set up" else
            f"Start it: `multipass start {settings.noca.workbench_vm}`." if target["kind"] == "workbench" else "")

    # Services ------------------------------------------------------------------------------------------------------
    try:
        searx = net.request("GET", f"{settings.searxng_url}/search?q=qwen&format=json", timeout=5).status
    except net.NetError:
        searx = 0
    add("Web search (SearXNG)", searx == 200, f"answered {searx}" if searx else "not reachable",
        "Run `docker start qwen-searxng`.", optional=True)
    try:
        health = net.request("GET", f"http://127.0.0.1:{settings.port}/api/health", timeout=3).status
    except net.NetError:
        health = 0
    add("Qwen's core", health == 200, "running" if health == 200 else "not running",
        "Open the Qwen app (it runs the core), or run `qwenbot serve`.", optional=True)
    tailscale = which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    status = runner([tailscale, "status", "--json"], timeout=10)
    state = ""
    if status.ok:
        try:
            state = json.loads(status.out).get("BackendState", "")
        except ValueError:
            state = ""
    add("Tailscale (paired devices)", state == "Running", state or "not installed or not signed in",
        "Open Tailscale and sign in, to talk to Qwen from your phone.", optional=True)
    return found


def report(found: list[Check]) -> tuple[str, int]:
    lines, failures = [], 0
    for check in found:
        if check.ok:
            lines.append(f"  ok   {check.name}: {check.detail}")
        else:
            failures += 0 if check.optional else 1
            mark = "note" if check.optional else "FIX "
            lines.append(f"  {mark} {check.name}: {check.detail}" + (f"\n         -> {check.fix}" if check.fix else ""))
    lines.append("" if failures else "\nEverything Qwen needs is in place.")
    if failures:
        lines.append(f"\n{failures} thing{'s' if failures > 1 else ''} to fix before Qwen can do everything.")
    return "\n".join(lines), failures
