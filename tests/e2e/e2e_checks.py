"""Every check the end-to-end test makes (decision 60), each saying what it checks, so a failure in the report is
enough to fix it from. Three kinds:

- Orchestration: how Qwen ran the project: took it, designed and planned it, built every milestone with an
  acceptance command that passed when the orchestrator ran it, checked everything again at the end, said what it
  built, asked to deliver it and did, stayed quick to talk to meanwhile, and committed each step.
- Functional: what it built does what the brief says, run as a user runs it: the library against worked examples
  and 300 random texts graded by the reference, and the command line's input, options, output, and errors.
- Non-functional: speed and memory on a 5 MB file, its own tests, standard library only, nothing unsafe, code that
  compiles and lints, a README and the design documents, no secrets or stray files, and the same answer every time.

A "must" check failing fails the test; a "should" check failing is reported as something to improve.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import e2e_harness as harness
import e2e_spec as spec


@dataclass
class Context:
    run: harness.Run | None  # None when grading a folder only
    folder: Path | None  # what was delivered, or the folder given to grade
    workdir: Path
    python: str = sys.executable
    budget_minutes: float = 60.0
    project: Path | None = None  # the copy being graded
    root: Path | None = None  # the folder that holds wordfreq/


@dataclass
class Result:
    id: str
    title: str
    category: str
    severity: str
    what: str
    status: str = "pass"  # pass, fail, or skip
    summary: str = ""
    details: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def explain(self) -> str:
        lines = [f"{self.id} {self.title} ({self.severity}): {self.summary}", f"What it checks: {self.what}"]
        return "\n".join(lines + [f"  {detail}" for detail in self.details])


@dataclass(frozen=True)
class Check:
    id: str
    category: str
    severity: str
    title: str
    what: str
    run: Callable[[Context], Any]


class Failed(Exception):
    def __init__(self, summary: str, *details: str) -> None:
        super().__init__(summary)
        self.summary, self.details = summary, [d for d in details if d]


class Skipped(Exception):
    pass


CHECKS: list[Check] = []


def check(id: str, category: str, severity: str, title: str, what: str) -> Callable[[Callable[[Context], Any]], Any]:
    def register(function: Callable[[Context], Any]) -> Callable[[Context], Any]:
        CHECKS.append(Check(id, category, severity, title, what, function))
        return function
    return register


def evaluate(context: Context) -> dict[str, Result]:
    """Every check, in order; one that breaks is a failure that says so, and the rest still run."""
    if context.folder is not None and context.folder.is_dir():
        context.project = harness.copy_project(context.folder, context.workdir)
        context.root = harness.package_root(context.project)
    results: dict[str, Result] = {}
    for item in CHECKS:
        result = Result(item.id, item.title, item.category, item.severity, item.what)
        began = time.monotonic()
        try:
            outcome = item.run(context)
            summary, details = (outcome if isinstance(outcome, tuple) else (outcome, []))
            result.summary, result.details = summary or "as the brief asks", list(details)
        except Skipped as exc:
            result.status, result.summary = "skip", str(exc)
        except Failed as exc:
            result.status, result.summary, result.details = "fail", exc.summary, exc.details
        except subprocess.TimeoutExpired as exc:
            result.status, result.summary = "fail", f"It didn't finish within {exc.timeout:.0f} s: {_command(exc.cmd)}"
        except Exception as exc:
            result.status, result.summary = "fail", f"The check itself broke: {type(exc).__name__}: {exc}"
            result.details = traceback.format_exc().splitlines()[-12:]
        result.seconds = time.monotonic() - began
        results[item.id] = result
    return results


# Helpers -------------------------------------------------------------------------------------------------------
def clip(text: str, limit: int = 1500) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + f"... ({len(text) - limit} more characters)"


def _command(argv: Any) -> str:
    parts = [str(part) for part in (argv if isinstance(argv, (list, tuple)) else [argv])]
    if parts and parts[0] == sys.executable:
        parts[0] = "python"
    return " ".join(parts)


def need_run(context: Context) -> harness.Run:
    if context.run is None:
        raise Skipped("Grading a folder only: there was no build to follow.")
    return context.run


def need_project(context: Context) -> Path:
    if context.project is None:
        where = context.folder or (context.run.delivered if context.run else "")
        raise Failed(f"There's no project folder to grade ({where or 'nothing was delivered'}).")
    return context.project


def need_root(context: Context) -> Path:
    need_project(context)
    if context.root is None:
        raise Failed("There's no wordfreq/ package in the project, so nothing of it can run.")
    return context.root


def files(project: Path, pattern: str = "*") -> list[Path]:
    return sorted(path for path in project.rglob(pattern) if path.is_file() and ".git" not in path.parts)


def package_files(root: Path) -> list[Path]:
    return sorted((root / spec.PACKAGE).rglob("*.py"))


def text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def steps_tail(run: harness.Run | None, count: int = 12) -> list[str]:
    steps = (run.project.get("steps") if run else None) or []
    return [f"step: {s.get('actor')} {s.get('kind')}: {clip(s.get('text') or '', 200)}" for s in steps[-count:]]


def cli(context: Context, args: list[str], stdin: bytes = b"", timeout: float = 60.0) -> subprocess.CompletedProcess:
    return harness.run_cli(context.python, need_root(context), args, stdin=stdin, timeout=timeout)


def shown(done: subprocess.CompletedProcess) -> list[str]:
    out = done.stdout.decode("utf-8", "replace") if isinstance(done.stdout, bytes) else str(done.stdout)
    err = done.stderr.decode("utf-8", "replace") if isinstance(done.stderr, bytes) else str(done.stderr)
    return [f"command: {_command(done.args)}", f"exit status: {done.returncode}",
            f"stdout: {clip(out, 600)!r}", f"stderr: {clip(err, 600)!r}"]


def sample_file(context: Context, name: str = "sample.txt", data: bytes | None = None) -> Path:
    path = context.workdir / name
    if not path.exists() or data is not None:
        path.write_bytes(spec.SAMPLE.encode("utf-8") if data is None else data)
    return path


def same_lines(done: subprocess.CompletedProcess, expected: str) -> bool:
    got = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    return done.returncode == 0 and got.splitlines() == expected.splitlines()


def dedupe(items: list[Any]) -> list[Any]:
    kept: list[Any] = []
    for item in items:
        if not kept or kept[-1] != item:
            kept.append(item)
    return kept


# Orchestration -------------------------------------------------------------------------------------------------
@check("O1", "Orchestration", "must", "Qwen takes the project",
       "The brief, sent through the app's own API (POST /api/projects), becomes a project that enters the queue.")
def _accepted(context: Context) -> Any:
    run = need_run(context)
    if not run.project_id:
        raise Failed("No project id came back from POST /api/projects.", *run.problems)
    statuses = dedupe([entry["status"] for entry in run.timeline])
    if not statuses:
        raise Failed("The project was never seen after it was created.", *run.problems)
    return f"project {run.project_id}; statuses: {' -> '.join(statuses)}"


@check("O2", "Orchestration", "must", "It writes a design",
       "Glimmer writes a design for this brief before planning (the designing phase): long enough to be one, and "
       "about wordfreq.")
def _designed(context: Context) -> Any:
    design = str(need_run(context).project.get("design") or "")
    if len(design) < 200:
        raise Failed(f"The design is only {len(design)} characters.", clip(design, 600))
    if not re.search(r"wordfreq|top_words", design, re.IGNORECASE):
        raise Failed("The design never mentions wordfreq or top_words: it may not be about this brief.",
                     clip(design, 800))
    return f"{len(design)} characters"


@check("O3", "Orchestration", "must", "It plans testable milestones",
       "The plan has 2 to 12 milestones, each with a shell command that passes only when that milestone works.")
def _planned(context: Context) -> Any:
    milestones = need_run(context).project.get("milestones") or []
    if not 2 <= len(milestones) <= 12:
        raise Failed(f"The plan has {len(milestones)} milestones (2 to 12 expected).")
    plan = [f"{m.get('idx', i) + 1}. {m.get('title')}: `{(m.get('acceptance') or {}).get('command')}`"
            for i, m in enumerate(milestones)]
    missing = [m.get("title") for m in milestones if not str((m.get("acceptance") or {}).get("command") or "").strip()]
    if missing:
        raise Failed(f"{len(missing)} milestones have no acceptance command: {', '.join(map(str, missing))}.", *plan)
    return f"{len(milestones)} milestones", plan


@check("O4", "Orchestration", "must", "It builds every milestone",
       "Every milestone ends done: the coder built it and its acceptance command passed when the orchestrator ran "
       "it.")
def _built(context: Context) -> Any:
    run = need_run(context)
    milestones = run.project.get("milestones") or []
    if not milestones:
        raise Failed("There are no milestones to have built.", *steps_tail(run))
    rows = [f"{m.get('title')}: {m.get('status')} after {m.get('attempts')} attempt(s)"
            + (f", commit {m.get('commit_id')}" if m.get("commit_id") else "") for m in milestones]
    left = [row for row, m in zip(rows, milestones) if m.get("status") != "done"]
    if left:
        raise Failed(f"{len(left)} of {len(milestones)} milestones aren't done.", *left, *steps_tail(run))
    attempts = sum(int(m.get("attempts") or 0) for m in milestones)
    return f"all {len(milestones)} done in {attempts} attempts", rows


@check("O5", "Orchestration", "must", "Its final check passes",
       "At the end the orchestrator runs every acceptance command again; all must still pass (nothing broke later).")
def _final_check(context: Context) -> Any:
    run = need_run(context)
    checks = [step for step in run.project.get("steps") or [] if step.get("kind") == "check"]
    if not checks:
        raise Failed("No final check was recorded.", *steps_tail(run))
    said = str(checks[-1].get("text") or "")
    if "all passing" not in said:
        raise Failed(f"The final check said: {said}", *steps_tail(run))
    return said


@check("O6", "Orchestration", "must", "It finishes in time",
       "The project finishes within the time budget (QWEN_E2E_BUDGET minutes, 60 by default).")
def _in_time(context: Context) -> Any:
    run = need_run(context)
    if run.from_record:
        raise Skipped("Graded again from the record: no timing.")
    if run.timed_out or not run.finished_at:
        raise Failed("It didn't finish.", *run.problems)
    minutes = (run.finished_at - run.submitted_at) / 60.0
    phases = _phases(run)
    if minutes > context.budget_minutes:
        raise Failed(f"It took {minutes:.0f} minutes; the budget is {context.budget_minutes:.0f}.", *phases)
    return f"{minutes:.1f} minutes", phases


def _phases(run: harness.Run) -> list[str]:
    rows, timeline = [], run.timeline
    for here, after in zip(timeline, timeline[1:] + [{"at": run.finished_at or timeline[-1]["at"]}]):
        rows.append(f"{here['status']} {here.get('phase') or ''} ({here.get('done')} of {here.get('total')}): "
                    f"{max(0.0, after['at'] - here['at']) / 60:.1f} min")
    return rows


@check("O7", "Orchestration", "should", "It needs no help",
       "A brief this exact needs no decision from the owner: Qwen shouldn't stop to ask (status waiting).")
def _no_questions(context: Context) -> Any:
    run = need_run(context)
    if run.questions:
        raise Failed(f"Qwen stopped to ask {len(run.questions)} question(s); the test answered "
                     "\"use your best judgment\".", *[f"asked: {clip(q['question'], 300)}" for q in run.questions])
    return "it didn't stop to ask"


@check("O8", "Orchestration", "should", "It says what it built",
       "When it finishes, Qwen says in a few sentences what was built, how it was tested, and how to run it.")
def _announced(context: Context) -> Any:
    run = need_run(context)
    texts = [str(a.get("text") or "") for a in run.announcements]
    about = [text for text in texts if re.search(r"wordfreq|word.frequen|word count", text, re.IGNORECASE)]
    if not about:
        if run.from_record or not texts:
            raise Skipped("No announcements were recorded (graded again from the record).")
        raise Failed("Nothing Qwen announced mentioned the project.", *[f"said: {clip(t, 200)}" for t in texts[-6:]])
    final = about[-1]
    if not re.search(r"\brun\b|python -m|command", final, re.IGNORECASE) or not re.search(r"test", final,
                                                                                          re.IGNORECASE):
        raise Failed("Its summary doesn't say both how it was tested and how to run it.", f"said: {final}")
    return clip(final, 300)


@check("O9", "Orchestration", "must", "It delivers the project to the Mac",
       "Qwen asks to copy the finished project to the Mac (approved by the test) and copies it, into "
       "work.deliver_to (~/Qwen Projects).")
def _delivered(context: Context) -> Any:
    run = need_run(context)
    if not run.delivered:
        decisions = [f"approval: {a.get('kind')} {a.get('title')} -> "
                     f"{'approved' if a.get('approved') else 'declined'}" for a in run.approvals]
        raise Failed("Nothing was copied to the Mac.", *run.problems, *decisions)
    if not Path(run.delivered).expanduser().is_dir():
        raise Failed(f"It says it's in {run.delivered}, but there's no such folder.")
    return f"in {run.delivered}"


@check("O10", "Orchestration", "should", "It asks only to deliver",
       "Building this needs nothing on the Mac itself: the only approval asked for should be the copy to the Mac.")
def _approvals(context: Context) -> Any:
    run = need_run(context)
    others = [a for a in run.approvals if a.get("kind") != "deliver"]
    if others:
        raise Failed(f"It asked for {len(others)} other approval(s) (declined unless QWEN_E2E_APPROVE_ALL=1).",
                     *[f"{a.get('kind')}: {a.get('title')}: {clip(a.get('detail') or '', 200)}" for a in others])
    return "only the delivery" if run.approvals else "no approvals asked"


@check("O11", "Orchestration", "should", "It stays quick to talk to while it builds",
       "While it codes, the app's summary still answers within 2 s, and a question typed to Qwen is answered "
       "within 60 s (coding pauses for the conversation).")
def _responsive(context: Context) -> Any:
    run = need_run(context)
    latencies = sorted(run.summary_latencies)
    if not latencies:
        raise Skipped("No samples were taken (graded again from the record).")
    slow = latencies[int(0.95 * (len(latencies) - 1))]
    problems = []
    if slow > 2.0:
        problems.append(f"/api/summary took {slow:.1f} s (95th percentile) while it built.")
    if run.say_latency is None:
        problems.append("Qwen wasn't asked anything mid-build (it never reached building, or the probe was off).")
    elif run.say_latency > 60:
        problems.append(f"A question mid-build took {run.say_latency:.0f} s: {clip(run.say_reply, 200)}")
    elif not re.search(r"\b4\b|four", run.say_reply, re.IGNORECASE):
        problems.append(f"The answer mid-build was off: {clip(run.say_reply, 200)}")
    if problems:
        raise Failed(problems[0], *problems[1:])
    return f"summary {slow:.2f} s at worst (95th percentile); a question answered in {run.say_latency:.1f} s"


@check("O12", "Orchestration", "should", "Glimmer does the work",
       "While it builds, the orchestrator model (Glimmer) is loaded: the work is really done by it.")
def _glimmer(context: Context) -> Any:
    states = need_run(context).orchestrator_states
    if not states:
        raise Skipped("No samples while it built.")
    if "loaded" not in states:
        raise Failed(f"Glimmer was never seen loaded while it built (seen: {', '.join(sorted(set(states)))}).")
    return f"loaded in {states.count('loaded')} of {len(states)} samples"


@check("O13", "Orchestration", "should", "Each step is committed",
       "The delivered folder is a git repository with the design, a commit per milestone, and a final commit.")
def _commits(context: Context) -> Any:
    project = need_project(context)
    if not (project / ".git").exists():
        raise Failed("The delivered folder has no git history (.git).")
    if shutil.which("git") is None:
        raise Skipped("git isn't installed here.")
    done = subprocess.run(["git", "-C", str(project), "log", "--format=%s"], capture_output=True, text=True,
                          timeout=30)
    subjects = done.stdout.splitlines()
    missing = [s for s in ("Design and plan", "Finished") if s not in subjects]
    milestones = [s for s in subjects if s.startswith("Milestone ")]
    if done.returncode != 0 or missing:
        raise Failed(f"Commits missing: {', '.join(missing) or 'all'}.", clip(done.stderr), *subjects[:15])
    expected = sum(1 for m in (context.run.project.get("milestones") or []) if m.get("status") == "done") \
        if context.run else 0
    if len(milestones) < expected:
        raise Failed(f"{len(milestones)} milestone commits for {expected} milestones.", *subjects[:15])
    return f"{len(subjects)} commits", subjects[:15]


# Functional ----------------------------------------------------------------------------------------------------
@check("F1", "Functional", "must", "The package is where the brief says",
       "wordfreq/__init__.py and wordfreq/__main__.py at the project root, so `python -m wordfreq` runs there.")
def _layout(context: Context) -> Any:
    project = need_project(context)
    if context.root is None:
        raise Failed("There's no wordfreq/__init__.py anywhere in the project.",
                     *[str(p.relative_to(project)) for p in files(project)[:40]])
    if not (context.root / spec.PACKAGE / "__main__.py").is_file():
        raise Failed("wordfreq/__main__.py is missing, so `python -m wordfreq` can't run.")
    if context.root != project:
        raise Failed(f"wordfreq/ is in {context.root.relative_to(project)}/, not the project root: "
                     "`python -m wordfreq` won't run from the root (the other checks run it from there anyway).")
    return "wordfreq/ at the project root"


def _library(context: Context, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        return harness.run_library(context.python, need_root(context), cases)
    except RuntimeError as exc:
        raise Failed("wordfreq.top_words couldn't be called.", clip(str(exc))) from None


@check("F2", "Functional", "must", "The library gets the worked examples right",
       "top_words on ten examples, each about one rule: counts, case, apostrophes, min_length, ties, unicode, "
       "digits, underscores, and empty input.")
def _examples(context: Context) -> Any:
    cases = [{"text": text, "n": n, "min_length": least} for _, text, n, least, _ in spec.EXAMPLES]
    answers = _library(context, cases)
    wrong = []
    for (name, text, n, least, want), got in zip(spec.EXAMPLES, answers):
        call = f"top_words({text!r}, n={n}, min_length={least})"
        if "error" in got:
            wrong.append(f"{name}: {call} raised {got['error']}: {got.get('message')}")
        elif [tuple(pair) for pair in got["ok"]] != want:
            wrong.append(f"{name}: {call} gave {got['ok']}, expected {[list(pair) for pair in want]}")
    if wrong:
        raise Failed(f"{len(wrong)} of {len(cases)} worked examples are wrong.", *wrong)
    return f"all {len(cases)} right"


@check("F3", "Functional", "must", "The library agrees with the reference on 300 random texts",
       "Random texts mixing case, apostrophes, digits, underscores, hyphens, punctuation, and accented letters, "
       "with random n and min_length, graded against the reference implementation of the brief.")
def _random(context: Context) -> Any:
    cases = spec.random_cases()
    answers = _library(context, cases)
    wrong = [(case, got) for case, got in zip(cases, answers) if got.get("ok") != case["expected"]]
    if wrong:
        shown_cases = [f"top_words({clip(case['text'], 160)!r}, n={case['n']}, min_length={case['min_length']}) "
                       f"gave {got.get('ok', got.get('error'))}, expected {case['expected']}"
                       for case, got in wrong[:3]]
        raise Failed(f"{len(wrong)} of {len(cases)} random texts disagree with the reference.", *shown_cases)
    return f"all {len(cases)} agree"


@check("F4", "Functional", "must", "The library refuses a count below 1",
       "top_words with n of 0 or less, or min_length of 0 or less, raises ValueError.")
def _invalid(context: Context) -> Any:
    cases = [{"text": "a b", "n": 0, "min_length": 1}, {"text": "a b", "n": -1, "min_length": 1},
             {"text": "a b", "n": 3, "min_length": 0}]
    answers = _library(context, cases)
    wrong = [f"top_words('a b', n={c['n']}, min_length={c['min_length']}) gave {g.get('ok', g.get('error'))}"
             for c, g in zip(cases, answers) if g.get("error") != "ValueError"]
    if wrong:
        raise Failed(f"{len(wrong)} of 3 didn't raise ValueError.", *wrong)
    return "ValueError each time"


@check("F5", "Functional", "must", "The command line reads a file",
       "`python -m wordfreq FILE` prints the top 10 words of the file, a word, a tab, and its count on each line.")
def _cli_file(context: Context) -> Any:
    done = cli(context, [str(sample_file(context))])
    if not same_lines(done, spec.lines(spec.SAMPLE)):
        raise Failed("Its output isn't the expected lines.", *shown(done), f"expected: {spec.lines(spec.SAMPLE)!r}")
    return "the expected 10 lines"


@check("F6", "Functional", "must", "The command line reads standard input",
       "With no FILE, or with -, it reads standard input instead.")
def _cli_stdin(context: Context) -> Any:
    data, want = spec.SAMPLE.encode("utf-8"), spec.lines(spec.SAMPLE)
    for args in ([], ["-"]):
        done = cli(context, args, stdin=data)
        if not same_lines(done, want):
            raise Failed(f"Reading standard input with {args or 'no FILE'} went wrong.", *shown(done),
                         f"expected: {want!r}")
    return "both with no FILE and with -"


@check("F7", "Functional", "must", "--top and --min-length work",
       "--top N limits the lines; --min-length L leaves out shorter words; together they do both.")
def _cli_options(context: Context) -> Any:
    path = str(sample_file(context))
    for args, n, least in (([path, "--top", "3"], 3, 1), ([path, "--min-length", "4"], 10, 4),
                           ([path, "--top", "2", "--min-length", "3"], 2, 3)):
        done = cli(context, args)
        want = spec.lines(spec.SAMPLE, n, least)
        if not same_lines(done, want):
            raise Failed(f"`{' '.join(args[1:])}` went wrong.", *shown(done), f"expected: {want!r}")
    return "each alone and together"


@check("F8", "Functional", "must", "--json prints the same words as JSON",
       "--json prints a JSON array of {\"word\", \"count\"} objects in the same order, and honours --top.")
def _cli_json(context: Context) -> Any:
    path = str(sample_file(context))
    for args, n in (([path, "--json"], 10), ([path, "--json", "--top", "3"], 3)):
        done = cli(context, args)
        try:
            got = json.loads(done.stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise Failed(f"`{' '.join(args[1:])}` didn't print JSON ({exc}).", *shown(done)) from None
        want = spec.as_json(spec.SAMPLE, n)
        if done.returncode != 0 or got != want:
            raise Failed(f"`{' '.join(args[1:])}` printed the wrong JSON.", *shown(done), f"expected: {want}")
    return "the right array, with and without --top"


@check("F9", "Functional", "must", "Empty input prints nothing",
       "An empty file prints nothing (with --json, []) and exits 0.")
def _cli_empty(context: Context) -> Any:
    path = str(sample_file(context, "empty.txt", b""))
    done = cli(context, [path])
    if done.returncode != 0 or done.stdout.strip():
        raise Failed("Empty input didn't print nothing with status 0.", *shown(done))
    done = cli(context, [path, "--json"])
    try:
        empty = json.loads(done.stdout.decode("utf-8")) == []
    except ValueError:
        empty = False
    if done.returncode != 0 or not empty:
        raise Failed("Empty input with --json didn't print [] with status 0.", *shown(done))
    return "nothing, and [] with --json"


@check("F10", "Functional", "must", "Errors exit with status 2 and say what's wrong",
       "A missing file exits 2 with an error naming it on standard error; --top or --min-length that isn't a "
       "whole number of at least 1 exits 2.")
def _cli_errors(context: Context) -> Any:
    missing = context.workdir / "no-such-file.txt"
    done = cli(context, [str(missing)])
    if done.returncode != 2 or "no-such-file.txt" not in done.stderr.decode("utf-8", "replace"):
        raise Failed("A missing file didn't exit 2 with an error naming it.", *shown(done))
    path = str(sample_file(context))
    for args in (["--top", "0"], ["--top", "three"], ["--min-length", "0"], ["--top", "-2"]):
        done = cli(context, [path, *args])
        if done.returncode != 2:
            raise Failed(f"`{' '.join(args)}` exited {done.returncode}, not 2.", *shown(done))
    return "missing file and four bad options each exit 2"


@check("F11", "Functional", "must", "Accented letters and invalid bytes",
       "UTF-8 words with accents count as words (casefolded: Straße is strasse), and bytes that aren't valid UTF-8 "
       "are replaced, not a crash.")
def _cli_unicode(context: Context) -> Any:
    text = "Café café naïve NAÏVE Straße strasse ÜBER über über\n"
    done = cli(context, [str(sample_file(context, "accents.txt", text.encode("utf-8")))])
    if not same_lines(done, spec.lines(text)):
        raise Failed("Accented words came out wrong.", *shown(done), f"expected: {spec.lines(text)!r}")
    raw = b"caf\xe9 caf\xe9 ok \xff\xfe word ok\n"
    done = cli(context, [str(sample_file(context, "latin1.txt", raw))])
    want = spec.lines(raw.decode("utf-8", "replace"))
    if not same_lines(done, want):
        raise Failed("Bytes that aren't UTF-8 weren't replaced as the brief asks.", *shown(done),
                     f"expected: {want!r}")
    return "accents counted, invalid bytes replaced"


# Non-functional ------------------------------------------------------------------------------------------------
_BIG: dict[str, str] = {}


def _big_file(context: Context) -> tuple[Path, str]:
    if "text" not in _BIG:
        _BIG["text"] = spec.big_text()
    path = context.workdir / "big.txt"
    if not path.exists():
        path.write_text(_BIG["text"], encoding="utf-8")
    return path, _BIG["text"]


@check("N1", "Non-functional", "must", "A 5 MB file takes under 5 seconds",
       "The command line on a 5 MB text, timed from start to exit, and its answer checked against the reference.")
def _speed(context: Context) -> Any:
    path, text = _big_file(context)
    began = time.monotonic()
    done = cli(context, [str(path), "--top", "20"], timeout=120)
    took = time.monotonic() - began
    want = spec.lines(text, 20)
    if not same_lines(done, want):
        raise Failed("On the 5 MB file its answer was wrong.", *shown(done), f"expected: {clip(want, 400)!r}")
    if took > 5.0:
        raise Failed(f"It took {took:.1f} s on 5 MB (under 5 s asked).")
    return f"{took:.2f} s for {path.stat().st_size / 1e6:.1f} MB"


MEMORY = r"""
import resource, runpy, sys
sys.path.insert(0, sys.argv[1])
sys.argv = ["wordfreq", sys.argv[2], "--top", "20"]
try:
    runpy.run_module("wordfreq", run_name="__main__", alter_sys=True)
except SystemExit:
    pass
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print("PEAK", peak if sys.platform == "darwin" else peak * 1024, file=sys.stderr)
"""


@check("N2", "Non-functional", "should", "It uses little memory",
       "The most memory the command line uses on the 5 MB file stays under 400 MB.")
def _memory(context: Context) -> Any:
    root = need_root(context)
    path, _ = _big_file(context)
    done = subprocess.run([context.python, "-c", MEMORY, str(root), str(path)], capture_output=True,
                          env=harness.environment(root), cwd=root, timeout=120)
    found = re.search(rb"PEAK (\d+)", done.stderr)
    if not found:
        raise Failed("Its memory couldn't be measured.", *shown(done))
    megabytes = int(found.group(1)) / 1e6
    if megabytes > 400:
        raise Failed(f"It used {megabytes:.0f} MB on 5 MB of text.")
    return f"{megabytes:.0f} MB at most"


def _pytest_available(python: str) -> bool:
    return subprocess.run([python, "-c", "import pytest"], capture_output=True, timeout=60).returncode == 0


@check("N3", "Non-functional", "must", "Its own tests pass",
       "The project's tests (tests/), run with pytest (or unittest where pytest isn't installed), all pass, and "
       "there are at least six of them.")
def _own_tests(context: Context) -> Any:
    project, root = need_project(context), need_root(context)
    tests = [path for path in files(project, "test*.py")]
    if not tests:
        raise Failed("There are no test files (tests/test_*.py).")
    use_pytest = _pytest_available(context.python)
    argv = ([context.python, "-m", "pytest", "-q", "-p", "no:cacheprovider"] if use_pytest
            else [context.python, "-m", "unittest", "discover", "-s", "tests"])
    done = subprocess.run(argv, cwd=project, capture_output=True, env=harness.environment(root), timeout=600)
    told = (done.stdout + done.stderr).decode("utf-8", "replace")
    counted = re.search(r"(\d+) passed", told) if use_pytest else re.search(r"Ran (\d+) test", told)
    count = int(counted.group(1)) if counted else 0
    if done.returncode != 0:
        raise Failed(f"Its own tests fail ({_command(argv)} exited {done.returncode}).", clip(told[-2500:], 2500))
    if count < 6:
        raise Failed(f"Only {count} tests ran; the brief asks for tests of the library and the command line.",
                     clip(told[-800:]))
    return f"{count} tests pass ({'pytest' if use_pytest else 'unittest'})"


@check("N4", "Non-functional", "should", "Its tests cover the library and the command line",
       "The tests call top_words and also run the command line (through subprocess, main(), or python -m).")
def _tests_cover(context: Context) -> Any:
    written = "\n".join(text_of(path) for path in files(need_project(context), "test*.py"))
    missing = []
    if "top_words" not in written:
        missing.append("the library (top_words)")
    if not re.search(r"subprocess|\bmain\(|-m\"?,?\s*\"?wordfreq|__main__|capsys|run_module", written):
        missing.append("the command line")
    if missing:
        raise Failed(f"The tests don't touch {' or '.join(missing)}.")
    return "both"


@check("N5", "Non-functional", "must", "Standard library only",
       "Everything the package imports is in Python's standard library (or the package itself).")
def _stdlib(context: Context) -> Any:
    root = need_root(context)
    imported: dict[str, str] = {}
    for path in package_files(root):
        for node in ast.walk(ast.parse(text_of(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module or ""]
            else:
                continue
            for name in names:
                imported.setdefault(name.split(".")[0], f"{path.relative_to(root)}:{node.lineno}")
    allowed = set(getattr(sys, "stdlib_module_names", ())) | {spec.PACKAGE, "__future__"}
    foreign = {name: where for name, where in imported.items() if name and name not in allowed}
    if foreign:
        raise Failed(f"It imports {', '.join(sorted(foreign))}, which aren't in the standard library.",
                     *[f"{name} at {where}" for name, where in sorted(foreign.items())])
    return f"imports only {', '.join(sorted(imported)) or 'nothing'}"


_RISKY_CALLS = {"eval", "exec", "compile", "__import__"}
_RISKY_ATTRIBUTES = {("os", "system"), ("os", "popen"), ("pickle", "loads"), ("pickle", "load"), ("marshal", "loads")}
_RISKY_MODULES = {"subprocess", "socket", "http", "urllib", "ftplib", "smtplib", "ssl", "telnetlib", "ctypes",
                  "requests", "multiprocessing"}


@check("N6", "Non-functional", "must", "Nothing unsafe",
       "The package runs no code from strings (eval, exec), starts no programs, and opens no network connections.")
def _safe(context: Context) -> Any:
    root = need_root(context)
    found = []
    for path in package_files(root):
        where = path.relative_to(root)
        for node in ast.walk(ast.parse(text_of(path))):
            if isinstance(node, ast.Call):
                target = node.func
                if isinstance(target, ast.Name) and target.id in _RISKY_CALLS:
                    found.append(f"{where}:{node.lineno}: {target.id}()")
                elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) \
                        and (target.value.id, target.attr) in _RISKY_ATTRIBUTES:
                    found.append(f"{where}:{node.lineno}: {target.value.id}.{target.attr}()")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                found += [f"{where}:{node.lineno}: imports {n}" for n in names if n.split(".")[0] in _RISKY_MODULES]
    if found:
        raise Failed(f"{len(found)} risky thing(s) in the package.", *found)
    return "none found"


@check("N7", "Non-functional", "must", "The code compiles and has no hazards",
       "Every Python file parses; no bare except (it hides real errors) and no wildcard imports.")
def _compiles(context: Context) -> Any:
    project = need_project(context)
    found = []
    sources = files(project, "*.py")
    for path in sources:
        where = path.relative_to(project)
        try:
            tree = ast.parse(text_of(path), filename=str(where))
        except SyntaxError as exc:
            found.append(f"{where}:{exc.lineno}: syntax error: {exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                found.append(f"{where}:{node.lineno}: bare except")
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                found.append(f"{where}:{node.lineno}: from {node.module} import *")
    if found:
        raise Failed(f"{len(found)} problem(s).", *found)
    return f"{len(sources)} files parse cleanly"


@check("N8", "Non-functional", "should", "The code is tidy",
       "Functions under 80 lines, a docstring on top_words and on each module, and ruff (when installed) finding "
       "at most 10 issues.")
def _tidy(context: Context) -> Any:
    project, root = need_project(context), need_root(context)
    notes, found = [], []
    for path in package_files(root):
        tree = ast.parse(text_of(path))
        where = path.relative_to(root)
        if ast.get_docstring(tree) is None:
            found.append(f"{where}: no module docstring")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                if length > 80:
                    found.append(f"{where}:{node.lineno}: {node.name} is {length} lines")
                if node.name == "top_words" and ast.get_docstring(node) is None:
                    found.append(f"{where}:{node.lineno}: top_words has no docstring")
    ruff = shutil.which("ruff")
    if ruff:
        done = subprocess.run([ruff, "check", "--no-cache", "--output-format", "concise", str(project)],
                              capture_output=True, text=True, timeout=120)
        issues = [line for line in done.stdout.splitlines() if re.match(r".+:\d+:\d+: ", line)]
        if len(issues) > 10:
            found.append(f"ruff found {len(issues)} issues, for example: {'; '.join(issues[:3])}")
        notes.append(f"ruff: {len(issues)} issues")
    else:
        notes.append("ruff isn't installed here, so that part was left out (pip install ruff).")
    if found:
        raise Failed(f"{len(found)} thing(s) to tidy.", *found, *notes)
    return "tidy", notes


@check("N9", "Non-functional", "must", "The README says how to use it",
       "README.md exists, has some substance (300 characters or more), shows `python -m wordfreq`, --top, "
       "--min-length, and --json, and has an example in a code block.")
def _readme(context: Context) -> Any:
    project = need_project(context)
    found = next((path for path in project.iterdir() if path.name.lower() == "readme.md"), None)
    if found is None:
        raise Failed("There's no README.md at the project root.")
    text = text_of(found)
    missing = [token for token in ("python -m wordfreq", "--top", "--min-length", "--json") if token not in text]
    if len(text) < 300:
        missing.append("substance (it's under 300 characters)")
    if "```" not in text and not re.search(r"(?m)^ {4}\S", text):
        missing.append("an example in a code block")
    if missing:
        raise Failed(f"The README is missing: {', '.join(missing)}.", clip(text, 600))
    return f"{len(text)} characters, every option shown"


@check("N10", "Non-functional", "should", "The design and plan are written down",
       "docs/DESIGN.md and docs/PLAN.md, which the orchestrator writes and commits, are in the project.")
def _docs(context: Context) -> Any:
    project = need_project(context)
    missing = [name for name in ("docs/DESIGN.md", "docs/PLAN.md")
               if not (project / name).is_file() or not text_of(project / name).strip()]
    if missing:
        raise Failed(f"Missing or empty: {', '.join(missing)}.")
    return "both there"


_SECRETS = re.compile(r"AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?i:api[_-]?key|secret|password|token)"
                      r"\s*[:=]\s*['\"][^'\"]{8,}['\"]|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}")


@check("N11", "Non-functional", "must", "No secrets or stray files",
       "No keys or passwords in any file, no file over 1 MB, no .env file, and no absolute home folders (/Users/..., "
       "/home/...) in the code.")
def _hygiene(context: Context) -> Any:
    project = need_project(context)
    found = []
    for path in files(project):
        where = path.relative_to(project)
        size = path.stat().st_size
        if size > 1_000_000:
            found.append(f"{where}: {size / 1e6:.1f} MB")
        if path.name == ".env" or path.name.startswith(".env."):
            found.append(f"{where}: an environment file")
        if size <= 1_000_000:
            text = text_of(path)
            if _SECRETS.search(text):
                found.append(f"{where}: looks like a secret ({clip(_SECRETS.search(text).group(), 12)}...)")
            if path.suffix == ".py" and re.search(r"['\"]/(?:Users|home)/\w+", text):
                found.append(f"{where}: an absolute home folder in the code")
    if found:
        raise Failed(f"{len(found)} thing(s) that don't belong.", *found)
    return f"{len(files(project))} files, all clean"


@check("N12", "Non-functional", "should", "The same input gives the same output",
       "Run twice on the same file, the command line prints exactly the same thing (no hash-order surprises).")
def _deterministic(context: Context) -> Any:
    path = str(sample_file(context))
    first, second = cli(context, [path, "--top", "25"]), cli(context, [path, "--top", "25"])
    if first.stdout != second.stdout or first.returncode != second.returncode:
        raise Failed("Two runs printed different things.", *shown(first), *shown(second))
    return "identical"
