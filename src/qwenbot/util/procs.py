"""Running other programs: found on Homebrew's paths too (the app's children get launchd's short PATH), always with a
timeout, never through a shell, and with every failure turned into a plain sentence."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

SEARCH_PATH = os.pathsep.join(["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"),
                               "/usr/bin", "/bin", "/usr/sbin", "/sbin"])


@dataclass(frozen=True)
class Done:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def last_line(self) -> str:
        text = (self.err.strip() or self.out.strip()).splitlines()
        return text[-1].strip() if text else ""


def which(name: str, environ: Mapping[str, str] = os.environ) -> str | None:
    """A program on PATH, else on Homebrew's and ~/.local/bin (where NOCA's installer puts `noca`)."""
    return shutil.which(name, path=environ.get("PATH")) or shutil.which(name, path=SEARCH_PATH)


def environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """This process's environment with ``env`` on top, and the usual tool folders on PATH: what every command Qwen runs
    is given (``env`` is a list of changes, such as noca's DOCKER_HOST, never a whole environment)."""
    return {**os.environ, "PATH": os.environ.get("PATH", "") + os.pathsep + SEARCH_PATH, **(env or {})}


def run(args: Sequence[str], *, timeout: float = 120, stdin: str | None = None,
        env: Mapping[str, str] | None = None, cwd: str | Path | None = None) -> Done:
    """Run ``args`` to completion. A missing program or a timeout is a ``Done`` with code 127 or 124, never a raise."""
    merged = environment(env)
    try:
        finished = subprocess.run(list(args), input=stdin, capture_output=True, text=True, timeout=timeout,
                                  env=merged, cwd=cwd, check=False)
    except FileNotFoundError:
        return Done(127, "", f"{args[0]} isn't installed.")
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return Done(124, out, f"{args[0]} didn't finish within {timeout:g} s.")
    except OSError as exc:
        return Done(126, "", f"{args[0]} couldn't run: {exc}.")
    return Done(finished.returncode, finished.stdout, finished.stderr)
