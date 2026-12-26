"""The end-to-end test's report (decision 60): Markdown to read and to paste back into the chat, and JSON beside it.
Failures come first, each with what it checks, what happened, and the evidence (commands, exit statuses, output);
then the project's timeline and the environment, and, when something failed, the project's last steps and the end of
the core's log."""

from __future__ import annotations

import json
import platform
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from e2e_checks import Context, Result


def render(results: dict[str, Result], context: Context, *, began: float, home: Path | None = None) -> str:
    ordered = list(results.values())
    failed_must = [r for r in ordered if r.status == "fail" and r.severity == "must"]
    failed_should = [r for r in ordered if r.status == "fail" and r.severity == "should"]
    skipped = [r for r in ordered if r.status == "skip"]
    passed = [r for r in ordered if r.status == "pass"]
    graded = len(ordered) - len(skipped)
    lines = ["# Qwen end-to-end orchestration test", "",
             f"Run {time.strftime('%Y-%m-%d %H:%M', time.localtime(began))} · {_versions()}", "",
             f"**Result: {len(passed)} of {graded} checks passed** ({len(failed_must)} must-fix, "
             f"{len(failed_should)} should-fix, {len(skipped)} skipped).", ""]
    if failed_must or failed_should:
        lines += ["If anything failed, paste this whole report into the chat.", ""]
    lines += _project(context)
    for heading, group in (("Must fix", failed_must), ("Should fix", failed_should)):
        if group:
            lines += [f"## {heading} ({len(group)})", ""]
            for result in group:
                lines += [f"### {result.id} · {result.title} ({result.category})", "",
                          f"What it checks: {result.what}", "", f"What happened: {result.summary}", ""]
                if result.details:
                    lines += ["```", *[_plain(detail) for detail in result.details], "```", ""]
    if skipped:
        lines += [f"## Skipped ({len(skipped)})", ""] + [f"- {r.id} · {r.title}: {r.summary}" for r in skipped] + [""]
    lines += [f"## Passed ({len(passed)})", "", "| Check | Kind | Result |", "|---|---|---|"]
    lines += [f"| {r.id} · {r.title} | {r.category} | {_cell(r.summary)} |" for r in passed]
    lines.append("")
    if failed_must or failed_should:
        lines += _evidence(context, home)
    return "\n".join(lines).rstrip() + "\n"


def write(results: dict[str, Result], context: Context, *, began: float, home: Path | None = None) -> Path:
    """The report as Markdown and JSON, in ~/qwen-home/data/logs/e2e/ (and latest.md beside them)."""
    folder = (Path(home).expanduser() if home else Path.home() / "qwen-home") / "data" / "logs" / "e2e"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(began))
    text = render(results, context, began=began, home=home)
    path = folder / f"report-{stamp}.md"
    path.write_text(text, encoding="utf-8")
    (folder / "latest.md").write_text(text, encoding="utf-8")
    run = context.run
    data = {"began": began, "results": [asdict(r) for r in results.values()],
            "run": {key: value for key, value in (asdict(run).items() if run else []) if key != "project"},
            "project": run.project if run else None, "folder": str(context.folder or "")}
    (folder / f"report-{stamp}.json").write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return path


def _project(context: Context) -> list[str]:
    run = context.run
    lines = ["## The project", ""]
    if run is None:
        return lines + [f"Graded the folder {context.folder} (no build followed).", ""]
    project = run.project
    minutes = (run.finished_at - run.submitted_at) / 60 if run.finished_at and run.submitted_at else None
    lines += [f"- {project.get('title') or run.title} (id {run.project_id}): {project.get('status')}, "
              f"{project.get('done')} of {project.get('total')} milestones"
              + (f", {minutes:.1f} minutes" if minutes is not None else ""),
              f"- Delivered to: {run.delivered or 'nothing delivered'}"]
    if run.questions:
        lines.append(f"- Questions it asked: {len(run.questions)}")
    for problem in run.problems:
        lines.append(f"- Problem: {problem}")
    if run.timeline:
        lines += ["", "Timeline:", "", "```"]
        lines += [f"{time.strftime('%H:%M:%S', time.localtime(entry['at']))}  {entry['status']:<10} "
                  f"{entry.get('phase') or ''} ({entry.get('done')} of {entry.get('total')})" for entry in run.timeline]
        lines.append("```")
    return lines + [""]


def _evidence(context: Context, home: Path | None) -> list[str]:
    lines: list[str] = []
    steps = (context.run.project.get("steps") if context.run else None) or []
    if steps:
        lines += ["## The project's last steps", "", "```"]
        for step in steps[-25:]:
            when = time.strftime("%H:%M:%S", time.localtime(float(step.get("at") or 0)))
            lines.append(_plain(f"{when} {step.get('actor')} {step.get('kind')}: {step.get('text')}")[:300])
        lines += ["```", ""]
    log = (Path(home).expanduser() if home else Path.home() / "qwen-home") / "data" / "logs" / "app-core.log"
    if log.is_file():
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        lines += ["## The end of the core's log (app-core.log)", "", "```", *[_plain(line)[:300] for line in tail],
                  "```", ""]
    return lines


def _versions() -> str:
    parts = [f"Python {platform.python_version()}"]
    mac = platform.mac_ver()[0]
    parts.append(f"macOS {mac}" if mac else platform.platform())
    try:
        import qwenbot

        parts.insert(0, f"qwenbot {qwenbot.__version__}")
    except Exception:
        pass
    return " · ".join(parts)


def _plain(text: str) -> str:
    return str(text).replace("```", "'''")


def _cell(text: str) -> str:
    return _plain(text).replace("|", "/").replace("\n", " ")[:160]
