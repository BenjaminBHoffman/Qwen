"""Setting NOCA up for Qwen, step by step, safe to run again (the installer and ``qwenbot noca setup`` call it).

1. ``noca gateway start`` (OpenShell, on Colima's Docker socket).
2. The router: a ``local`` provider called ``qwenbot`` pointing at the model gateway, with ``noca/planning`` going to
   the orchestrator and ``noca/general`` to the brain (both read screenshots, which NOCA's own tasks send).
3. The workbench: ``noca vm create`` once (its name is saved at once, so a later failure can't orphan it), then
   given room to build, never less than NOCA gave it, and left running with NOCA's services up. Each run checks
   these again, so running setup again also repairs a workbench whose services stopped.
4. This Mac as a target: ``noca vm add local`` once (its terminal is used only after your approval).
5. Two Lite sandboxes, one linked to each target: Qwen's coder chooses every action itself, and the sandbox checks,
   sends, and records each one.

Each step reports what it did or why it couldn't; a failed step doesn't hide the ones after it, and a later run picks
up where it stopped (finished steps are recognised and skipped).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import settings as settings_module
from ..home import Home
from .cli import Noca, NocaError
from .targets import Targets

log = logging.getLogger(__name__)


@dataclass
class Step:
    name: str
    ok: bool
    message: str


def run_setup(home: Home, noca: Noca, targets: Targets, *, tag: str, gateway_url: str,
              say: Callable[[str], None] = print) -> list[Step]:
    settings = settings_module.load(home)
    steps: list[Step] = []

    def step(name: str, action: Callable[[], str]) -> bool:
        say(f"-> {name}")
        try:
            message = action()
            steps.append(Step(name, True, message))
            say(f"   {message}")
            return True
        except (NocaError, OSError, RuntimeError) as exc:
            steps.append(Step(name, False, str(exc)))
            say(f"   Couldn't: {exc}")
            for note in getattr(exc, "__notes__", ()):  # what NOCA printed, for the full story
                for line in str(note).splitlines():
                    say(f"      {line}")
            return False

    if not noca.available():
        return [Step("noca", False, "The noca command isn't installed; run the installer again.")]
    if tag and settings.noca.tag != tag:
        settings = settings_module.update(home, {"noca.tag": tag})
    tag = settings.noca.tag
    if not tag:
        return [Step("noca", False, "No NOCA release is recorded (noca.tag); run the installer again.")]

    if not step("Start NOCA's gateway", lambda: (noca.gateway_start(), "The gateway is running.")[1]):
        return steps
    step("Route NOCA's models to Qwen's gateway", lambda: (noca.router_ready(
        "qwen", gateway_url, {"noca/planning": "orchestrator", "noca/general": "orchestrator"}),
        f"NOCA's planning and screen work both go to Glimmer (the orchestrator), through {gateway_url}.")[1])

    def workbench() -> str:
        nonlocal settings
        name, made = settings.noca.workbench_vm, False
        info = targets.vm_info(name) if name else {"state": "missing"}
        if info.get("state") == "unknown":  # Multipass didn't answer: don't make a second workbench
            raise RuntimeError(f"Multipass couldn't say how the workbench {name} is: {info.get('problem')}")
        if info.get("state") == "missing":
            name, url = noca.vm_create(tag)
            targets.remember(desktop_url=url)
            settings = settings_module.update(home, {"noca.workbench_vm": name})
            made = True
        notes = targets.resize(name, cpus=settings.noca.vm_cpus, memory_gb=settings.noca.vm_memory_gb,
                               disk_gb=settings.noca.vm_disk_gb)
        url = targets.state.get("desktop_url", "") if made else ""
        said = (f"Created the workbench {name}" if made else f"The workbench {name} is ready") + \
            ", with NOCA's services running" + (f"; watch its desktop at {url}." if url else ".")
        return said + "".join(f" Note: {note}." for note in notes)

    has_vm = step("Create the workbench VM", workbench)

    def mac() -> str:
        nonlocal settings
        if settings.noca.mac_target:
            return f"This Mac is already registered as {settings.noca.mac_target}."
        name = noca.vm_add_local(tag)
        settings = settings_module.update(home, {"noca.mac_target": name})
        return f"Registered this Mac as {name}; Qwen uses it only with your approval."

    has_mac = step("Register this Mac as a target", mac)

    def sandbox(name: str, target: str) -> Callable[[], str]:
        def make() -> str:
            if not noca.sandbox_exists(name):
                noca.sandbox_create(name, tag, lite=True)
            noca.sandbox_link(name, target)
            noca.session_start(name)
            return f"{name} is linked to {target}."
        return make

    settings = settings_module.load(home)
    if has_vm:
        step("Create the workbench's sandbox", sandbox(settings.noca.workbench_sandbox, settings.noca.workbench_vm))
    if has_mac:
        step("Create the Mac's sandbox", sandbox(settings.noca.mac_sandbox, settings.noca.mac_target))
    return steps


def summary(steps: list[Step]) -> dict[str, Any]:
    return {"ok": all(step.ok for step in steps), "steps": [step.__dict__ for step in steps]}
