"""The end-to-end test, run once (decision 60): give Qwen the project (or take one already built), grade it with
every check, and write the report. ``qwenbot e2e`` runs this directly; ``pytest tests/e2e`` runs it through
test_orchestration.py, a test per check.

Settings, from the command line or the environment (for pytest):
- QWEN_HOME: Qwen's home folder (~/qwen-home).
- QWEN_E2E_DIR: grade this folder only, without building anything.
- QWEN_E2E_PROJECT: grade this finished project again (its id), without building it again.
- QWEN_E2E_TIMEOUT: minutes to wait for the build (90). QWEN_E2E_BUDGET: minutes it should take (60).
- QWEN_E2E_APPROVE_ALL=1: approve whatever it asks (only the delivery otherwise).
- QWEN_E2E_PROBE=0: don't ask Qwen anything mid-build.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import e2e_checks as checks
import e2e_harness as harness
import e2e_report as report
import e2e_spec as spec

LAST_REPORT = ""


@dataclass
class Outcome:
    results: dict[str, checks.Result]
    context: checks.Context
    report: Path

    @property
    def must_failures(self) -> list[checks.Result]:
        return [r for r in self.results.values() if r.status == "fail" and r.severity == "must"]


def execute(*, home: Path, grade: str = "", project: str = "", timeout_minutes: float = 90.0,
            budget_minutes: float = 60.0, poll: float = 10.0, approve_all: bool = False, probe: bool = True,
            out: Callable[[str], None] = print) -> Outcome:
    global LAST_REPORT
    began = time.time()
    workdir = Path(tempfile.mkdtemp(prefix="qwen-e2e-"))
    run: harness.Run | None = None
    if grade:
        folder: Path | None = Path(grade).expanduser()
        out(f"Grading {folder} (nothing is built).")
    else:
        api = harness.QwenAPI(home)
        if project:
            run = harness.load_run(api, project)
            out(f"Grading project {project} again from Qwen's record.")
        else:
            run = harness.run_project(api, title=spec.TITLE, brief=spec.BRIEF, timeout=timeout_minutes * 60,
                                      poll=poll, approve_all=approve_all, probe=probe, log=out)
        folder = Path(run.delivered).expanduser() if run.delivered else None
    context = checks.Context(run=run, folder=folder, workdir=workdir, budget_minutes=budget_minutes)
    out(f"Checking it ({len(checks.CHECKS)} checks)...")
    results = checks.evaluate(context)
    path = report.write(results, context, began=began, home=home)
    LAST_REPORT = str(path)
    return Outcome(results, context, path)


def from_environment(out: Callable[[str], None] = print) -> Outcome:
    env = os.environ
    return execute(home=Path(env.get("QWEN_HOME") or "~/qwen-home").expanduser(),
                   grade=env.get("QWEN_E2E_DIR", ""), project=env.get("QWEN_E2E_PROJECT", ""),
                   timeout_minutes=float(env.get("QWEN_E2E_TIMEOUT") or 90),
                   budget_minutes=float(env.get("QWEN_E2E_BUDGET") or 60),
                   approve_all=env.get("QWEN_E2E_APPROVE_ALL") == "1", probe=env.get("QWEN_E2E_PROBE") != "0",
                   out=out)


def main(*, home: Path, grade: str = "", project: str = "", timeout_minutes: float = 90.0,
         out: Callable[[str], None] = print) -> int:
    """``qwenbot e2e``: 0 when every must check passed."""
    try:
        outcome = execute(home=home, grade=grade, project=project, timeout_minutes=timeout_minutes, out=out)
    except harness.QwenError as exc:
        out(f"The test couldn't start: {exc}")
        return 2
    results = list(outcome.results.values())
    for result in results:
        mark = {"pass": "ok  ", "fail": "FAIL" if result.severity == "must" else "warn", "skip": "skip"}[result.status]
        out(f"  {mark} {result.id:<4} {result.title}: {result.summary}")
    passed = sum(1 for r in results if r.status == "pass")
    graded = sum(1 for r in results if r.status != "skip")
    out(f"\n{passed} of {graded} checks passed. The report: {outcome.report}")
    if outcome.must_failures or any(r.status == "fail" for r in results):
        out("Paste the report into the chat and I'll go through what failed.")
    return 1 if outcome.must_failures else 0


if __name__ == "__main__":
    sys.exit(main(home=Path(os.environ.get("QWEN_HOME") or "~/qwen-home").expanduser(),
                  grade=sys.argv[1] if len(sys.argv) > 1 else ""))
