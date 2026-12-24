"""The LaunchAgents that start the assistant's services at login (spec §3.2, FR-I5, NFR-7.3).

Why: the local model, the voice server, the learning server, the job runs, and the morning brief must start by
themselves and come back if they crash. On a Mac that means one LaunchAgent per service. Generating them in code means
every one is a well-formed plist by construction, and the tests can check each, rather than trusting hand-typed XML.

Guarantees:
- ``com.assistant.voice`` (and, with learning on, ``com.assistant.hindsight``) start at login and are kept alive.
  With the Qwen app, the app runs the voice server instead (``app_agent_note`` says how to remove the agent).
  ``com.assistant.llama`` is written only with ``lifecycle.local_model: external``: otherwise the lifecycle runs the
  local model (decision 129). The job runs and the morning brief are Qwen's own schedules (decision 143), so
  ``com.assistant.jobs`` and ``com.assistant.brief`` are no longer written; ``retired_agents`` says how to remove them.
- Every program path is absolute (launchd doesn't expand ``~`` or search a shell's PATH), and every service gets a
  PATH that includes Homebrew and TeX, plus ``ASSISTANT_HOME``. Output goes to ``$ASSISTANT_HOME/logs``.
- Every server listens on 127.0.0.1 only (NFR-2.1). llama-server gets ``--host 127.0.0.1`` and the flags that keep
  Qwen4's Engram table on the SSD; Hindsight, which listens on every interface by default, gets
  ``HINDSIGHT_API_HOST=127.0.0.1``.
- ``check_plist`` re-reads a written file and lists anything wrong with it.

Security assumptions: the agents run as the owner, from the owner's own files. None holds a secret; keys stay in
``.env`` (chmod 600), which the assistant reads itself.
"""

from __future__ import annotations

import plistlib
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .localmodel import flags

PATH = "/opt/homebrew/bin:/usr/local/bin:/Library/TeX/texbin:/usr/bin:/bin:/usr/sbin:/sbin"
# The always-on agent's flags, used only with lifecycle.local_model: external (decision 129).
LLAMA_FLAGS = tuple(flags(8080, sleep_idle=True))


class LaunchdError(RuntimeError):
    """A program the agents need can't be found. The message says how to install it."""


@dataclass(frozen=True)
class Programs:
    home: Path
    assistant: Path
    llama_server: Path
    hindsight: Path | None = None


def find_programs(home: Path) -> Programs:
    """The programs on this Mac: ``assistant`` next to this Python, the rest from Homebrew or the PATH."""
    assistant = Path(sys.executable).parent / "assistant"
    if not assistant.exists():
        raise LaunchdError(f"`assistant` isn't installed next to {sys.executable}; run `pip install -e .` in the repo.")
    llama = shutil.which("llama-server", path=PATH)
    if llama is None:
        raise LaunchdError("llama-server isn't installed; run `brew install llama.cpp`.")
    hindsight = shutil.which("hindsight-api", path=f"{Path(sys.executable).parent}:{PATH}")
    return Programs(Path(home), assistant, Path(llama), Path(hindsight) if hindsight else None)


def agents(programs: Programs, *, learning: bool = False, local_model: str = "managed") -> dict[str, dict[str, Any]]:
    """Every LaunchAgent, by label: Hindsight's only when learning is on, the local model's only when it's external."""
    home, assistant = programs.home, str(programs.assistant)
    found: dict[str, dict[str, Any]] = {}
    if local_model == "external":
        found["com.assistant.llama"] = _agent("llama", [str(programs.llama_server), *LLAMA_FLAGS], home,
                                              keep_alive=True)
    found |= {
        "com.assistant.voice": _agent("voice", [assistant, "voice", "--serve"], home, keep_alive=True),
    }
    if learning:
        if programs.hindsight is None:
            raise LaunchdError("Learning is on, but hindsight-api isn't installed; see docs/SETUP.md.")
        found["com.assistant.hindsight"] = _agent("hindsight", [str(programs.hindsight)], home, keep_alive=True,
                                                  env={"HINDSIGHT_API_HOST": "127.0.0.1"})
    return found


def write_agents(programs: Programs, folder: Path, *, learning: bool = False,
                 local_model: str = "managed") -> list[Path]:
    """Write each agent to ``folder`` (normally ``~/Library/LaunchAgents``), checking each file as it's written."""
    folder.mkdir(parents=True, exist_ok=True)
    (programs.home / "logs").mkdir(parents=True, exist_ok=True)
    written = []
    for label, plist in agents(programs, learning=learning, local_model=local_model).items():
        path = folder / f"{label}.plist"
        path.write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML))
        path.chmod(0o644)
        problems = check_plist(path.read_bytes(), label)
        if problems:
            raise LaunchdError(f"{path} came out wrong: {'; '.join(problems)}")
        written.append(path)
    return written


def stale_llama_agent(folder: Path, local_model: str) -> str:
    """What to do about an old com.assistant.llama when the lifecycle runs the model; "" when nothing needs doing."""
    path = folder / "com.assistant.llama.plist"
    if local_model != "managed" or not path.exists():
        return ""
    return ("com.assistant.llama isn't needed any more: Qwen starts and stops the local model itself. Remove it with:\n"
            "  launchctl bootout gui/$(id -u)/com.assistant.llama\n"
            f"  rm '{path}'")


def app_agent_note(folder: Path) -> str:
    """With the Qwen app, the app runs the voice server as its own child (Q-APP5), so the agent that runs it should
    be left out; "" when it isn't loaded from ``folder``."""
    path = folder / "com.assistant.voice.plist"
    if not path.exists():
        return ""
    return ("If you use the Qwen app (macos/Qwen), it runs the voice server itself, so leave com.assistant.voice out "
            "(the app uses one that's running, but can't then pass on its microphone and Full Disk Access):\n"
            "  launchctl bootout gui/$(id -u)/com.assistant.voice\n"
            f"  rm '{path}'")


def retired_agents(folder: Path) -> str:
    """What to do about the old job-run and brief agents, which Qwen's scheduler replaced; "" when they're gone."""
    old = [label for label in ("com.assistant.jobs", "com.assistant.brief") if (folder / f"{label}.plist").exists()]
    if not old:
        return ""
    steps = "\n".join(f"  launchctl bootout gui/$(id -u)/{label}\n  rm '{folder / f'{label}.plist'}'" for label in old)
    return (f"{' and '.join(old)} aren't needed any more: Qwen's own schedules run the job runs and the morning brief "
            f"(`assistant schedules`). Remove {'it' if len(old) == 1 else 'them'} with:\n{steps}")


def check_plist(data: bytes, label: str) -> list[str]:
    """Everything wrong with a LaunchAgent file; empty when it's well formed and safe to load."""
    try:
        plist = plistlib.loads(data)
    except Exception as exc:
        return [f"it isn't a valid plist ({type(exc).__name__})"]
    if not isinstance(plist, dict):
        return ["it doesn't hold a dictionary"]
    problems = []
    if plist.get("Label") != label:
        problems.append(f"its Label is {plist.get('Label')!r}, not {label!r}")
    arguments = plist.get("ProgramArguments")
    if not isinstance(arguments, list) or not arguments or not all(isinstance(part, str) for part in arguments):
        problems.append("ProgramArguments must be a list of strings")
    elif not arguments[0].startswith("/"):
        problems.append(f"the program {arguments[0]!r} must be an absolute path")
    if "~" in plistlib.dumps(plist).decode("utf-8"):
        problems.append("it contains ~, which launchd doesn't expand")
    for key in ("StandardOutPath", "StandardErrorPath", "WorkingDirectory"):
        value = plist.get(key)
        if not isinstance(value, str) or not value.startswith("/"):
            problems.append(f"{key} must be an absolute path")
    if not plist.get("KeepAlive") and "StartCalendarInterval" not in plist:
        problems.append("it neither stays alive nor has a schedule, so it would never run")
    return problems


def _agent(
    name: str,
    arguments: list[str],
    home: Path,
    *,
    keep_alive: bool = False,
    calendar: list[dict[str, int]] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    plist: dict[str, Any] = {
        "Label": f"com.assistant.{name}",
        "ProgramArguments": arguments,
        "WorkingDirectory": str(home),
        "EnvironmentVariables": {"PATH": PATH, "ASSISTANT_HOME": str(home), **(env or {})},
        "StandardOutPath": str(home / "logs" / f"{name}.log"),
        "StandardErrorPath": str(home / "logs" / f"{name}.err.log"),
        "RunAtLoad": keep_alive,
    }
    if keep_alive:
        plist["KeepAlive"] = True
        plist["ProcessType"] = "Interactive"
    if calendar:
        plist["StartCalendarInterval"] = calendar
    return plist
