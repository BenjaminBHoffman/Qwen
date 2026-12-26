"""The end-to-end test's side of Qwen (decision 60): its API, a project taken through it from brief to delivery,
and the built project run the way a user would run it.

``run_project`` gives Qwen the brief through the same API the app uses, then watches until it's finished and
delivered: it records every status and phase change, approves only the copy to the Mac (anything else is declined
and reported, unless asked otherwise), answers a question with "use your best judgment", asks Qwen something
mid-build to see that the conversation stays quick, and samples which models are loaded. It never edits the
project; the checks grade a copy of what was delivered.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from e2e_spec import PACKAGE

FINISHED = ("done", "failed", "cancelled")
DELIVERY_WAIT = 600.0  # seconds after "done" for the copy to the Mac
ANSWER = "Use your best judgment, keep to the brief exactly as written, and carry on."
PROBE = "Quick check while you work: what's two plus two?"


class QwenError(RuntimeError):
    """Qwen's core couldn't be reached, or refused something; the message says what and how to fix it."""


class QwenAPI:
    """Qwen's local API, with the token and port the core writes into its home folder."""

    def __init__(self, home: Path | str, *, timeout: float = 30.0) -> None:
        self.home = Path(home).expanduser()
        self.timeout = timeout
        data = self.home / "data"
        try:
            self.token = (data / "token").read_text().strip()
        except OSError:
            raise QwenError(f"There's no token at {data / 'token'}: open the Qwen app so its core runs.") from None
        try:
            port = int((data / "port").read_text().strip())
        except (OSError, ValueError):
            port = 47600
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method: str, path: str, body: Any = None, *, timeout: float | None = None) -> tuple[Any, float]:
        """The answer, and how long it took in seconds."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"X-Qwen-Token": self.token, "Content-Type": "application/json"})
        began = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise QwenError(f"{method} {path} answered {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise QwenError(f"{method} {path} failed ({exc}): is the Qwen app open?") from None
        return (json.loads(payload) if payload else None), time.monotonic() - began

    def get(self, path: str, **options: Any) -> Any:
        return self.call("GET", path, **options)[0]

    def post(self, path: str, body: Any, **options: Any) -> Any:
        return self.call("POST", path, body, **options)[0]


@dataclass
class Run:
    """What happened while Qwen built the project."""

    project_id: str = ""
    title: str = ""
    submitted_at: float = 0.0  # wall-clock seconds
    finished_at: float = 0.0
    timeline: list[dict[str, Any]] = field(default_factory=list)  # each status or phase change
    project: dict[str, Any] = field(default_factory=dict)  # the last /api/projects/<id>: milestones and steps too
    approvals: list[dict[str, Any]] = field(default_factory=list)  # what it asked, and what the test decided
    questions: list[dict[str, str]] = field(default_factory=list)
    announcements: list[dict[str, Any]] = field(default_factory=list)  # what Qwen said about it meanwhile
    summary_latencies: list[float] = field(default_factory=list)
    say_latency: float | None = None
    say_reply: str = ""
    orchestrator_states: list[str] = field(default_factory=list)  # Glimmer's state at each poll while building
    timed_out: bool = False
    delivered: str = ""
    problems: list[str] = field(default_factory=list)  # what went wrong in the run itself
    from_record: bool = False  # graded again from the store: no timings or mid-build samples


def run_project(api: QwenAPI, *, title: str, brief: str, timeout: float, poll: float = 10.0,
                approve_all: bool = False, probe: bool = True, log: Callable[[str], None] = print,
                clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> Run:
    """Give Qwen the project and follow it to delivery, or until ``timeout`` seconds pass."""
    run = Run(title=title)
    summary = api.get("/api/summary")
    if summary.get("current"):
        run.problems.append(f"Another project was running ({summary['current'].get('title')}); this one waited for "
                            "it, and its time includes that wait.")
    created = api.post("/api/projects", {"title": title, "brief": brief})
    run.project_id, run.submitted_at = str(created["id"]), clock()
    log(f"Gave Qwen the project {title!r} (id {run.project_id}); following it (up to {timeout / 60:.0f} minutes).")
    seen: set[int] = set()
    decided: set[str] = set()
    last: tuple[Any, ...] | None = None
    deadline, done_at = clock() + timeout, None
    while True:
        project = api.get(f"/api/projects/{run.project_id}")
        run.project = project
        status = str(project.get("status"))
        key = (status, project.get("phase"), project.get("done"), project.get("total"))
        if key != last:
            last = key
            run.timeline.append({"at": clock(), "status": status, "phase": project.get("phase") or "",
                                 "done": project.get("done"), "total": project.get("total")})
            log(f"  {time.strftime('%H:%M:%S')}  {status:<10} {project.get('phase') or ''} "
                f"({project.get('done')} of {project.get('total')} milestones)")
        summary, took = api.call("GET", "/api/summary")
        run.summary_latencies.append(took)
        if status == "building":
            state = (((summary.get("models") or {}).get("roles") or {}).get("orchestrator") or {}).get("state")
            run.orchestrator_states.append(str(state))
        for event in summary.get("events") or []:
            if event.get("id") not in seen:
                seen.add(event.get("id"))
                if event.get("at", 0) >= run.submitted_at - 5:
                    run.announcements.append({"kind": event.get("kind"), "text": event.get("text") or ""})
        for approval in summary.get("approvals") or []:
            if approval.get("project_id") == run.project_id and approval.get("id") not in decided:
                decided.add(approval["id"])
                approve = approval.get("kind") == "deliver" or approve_all
                api.post(f"/api/approvals/{approval['id']}", {"approved": approve})
                run.approvals.append({"kind": approval.get("kind"), "title": approval.get("title"),
                                      "detail": approval.get("detail"), "approved": approve})
                log(f"  {'Approved' if approve else 'Declined'}: {approval.get('title')}")
        if status == "waiting" and project.get("question") and len(run.questions) < 3:
            question = str(project["question"])
            if not run.questions or run.questions[-1]["question"] != question:
                api.post(f"/api/projects/{run.project_id}/answer", {"answer": ANSWER})
                run.questions.append({"question": question, "answer": ANSWER})
                log(f"  Qwen asked: {question[:120]} (answered: use your best judgment)")
        if probe and run.say_latency is None and status == "building":
            try:
                reply, run.say_latency = api.call("POST", "/api/say", {"text": PROBE}, timeout=240)
                run.say_reply = str((reply or {}).get("reply") or "")
                log(f"  Asked Qwen something mid-build: answered in {run.say_latency:.1f} s.")
            except QwenError as exc:
                run.say_latency, run.say_reply = float("inf"), str(exc)
        if status in FINISHED:
            done_at = done_at or clock()
            run.finished_at = done_at
            if project.get("delivered_to"):
                run.delivered = str(project["delivered_to"])
                log(f"Delivered to {run.delivered}.")
                break
            if status != "done":
                run.problems.append(f"The project ended {status}: {project.get('phase') or ''}")
                break
            if clock() - done_at > DELIVERY_WAIT:
                run.problems.append("It finished, but wasn't copied to the Mac within 10 minutes.")
                break
        if clock() > deadline:
            run.timed_out = True
            run.problems.append(f"Not finished after {timeout / 60:.0f} minutes (status {status}).")
            break
        sleep(poll)
    run.project = api.get(f"/api/projects/{run.project_id}")
    return run


def load_run(api: QwenAPI, project_id: str) -> Run:
    """A finished project, to grade again without building it again (no timings or mid-build samples)."""
    project = api.get(f"/api/projects/{project_id}")
    run = Run(project_id=project_id, title=str(project.get("title") or ""), project=project,
              delivered=str(project.get("delivered_to") or ""), from_record=True)
    run.timeline.append({"at": float(project.get("updated") or 0), "status": project.get("status"),
                         "phase": project.get("phase") or "", "done": project.get("done"),
                         "total": project.get("total")})
    run.problems.append("Graded again from the record: the timings and the mid-build checks weren't taken.")
    return run


# The built project, run as a user would --------------------------------------------------------------------------
def copy_project(folder: Path, workdir: Path) -> Path:
    """A copy to grade, so nothing the checks run can change what was delivered."""
    target = workdir / "project"
    shutil.copytree(folder, target, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"), symlinks=True)
    return target


def package_root(project: Path) -> Path | None:
    """The folder holding wordfreq/: the project's root as asked, or src/; else wherever it is."""
    for root in (project, project / "src"):
        if (root / PACKAGE / "__init__.py").is_file():
            return root
    found = next((path for path in project.rglob(f"{PACKAGE}/__init__.py") if ".git" not in path.parts), None)
    return found.parent.parent if found else None


def environment(root: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST")}
    env.update({"PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def run_cli(python: str, root: Path, args: list[str], *, stdin: bytes = b"",
            timeout: float = 60.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([python, "-m", PACKAGE, *args], input=stdin, capture_output=True, cwd=root,
                          env=environment(root), timeout=timeout)


LIBRARY = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from wordfreq import top_words
answers = []
for case in json.load(sys.stdin):
    try:
        found = top_words(case["text"], n=case["n"], min_length=case["min_length"])
        answers.append({"ok": [[str(word), int(count)] for word, count in found]})
    except Exception as exc:
        answers.append({"error": type(exc).__name__, "message": str(exc)[:200]})
print(json.dumps(answers))
"""


def run_library(python: str, root: Path, cases: list[dict[str, Any]], *,
                timeout: float = 120.0) -> list[dict[str, Any]]:
    """wordfreq.top_words on each case, in its own process; each answer is {"ok": pairs} or {"error": name}."""
    done = subprocess.run([python, "-c", LIBRARY, str(root)], capture_output=True, cwd=root, env=environment(root),
                          input=json.dumps([{key: case[key] for key in ("text", "n", "min_length")}
                                            for case in cases]).encode(), timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError(f"importing or calling wordfreq.top_words failed (exit {done.returncode}):\n"
                           f"{done.stderr.decode('utf-8', 'replace')[-1500:]}")
    return json.loads(done.stdout.decode("utf-8"))
