"""Comparing coders on your own work (decision 21 in docs/DESIGN.md): the same brief, built once per coder, each in
its own workbench folder, then a side-by-side report.

Coders: ``glimmer`` (the orchestrator's model, the default), ``qwen4`` (the brain's model), and ``separate`` (the
model set as ``models.coder`` in qwen.yaml, such as Cascade-3, once downloaded). Glimmer still designs, plans, and
reviews every run, so only the coding changes.

The runs queue one after another like any project (the models can't share the Mac any finer), and the report reads
what the store recorded: status, milestones passed, attempts, tokens, and time from start to finish.
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from .store import Project, Store

CODERS = {"glimmer": "orchestrator", "qwen4": "brain", "separate": "coder"}
LABELS = {"orchestrator": "Glimmer 1.5", "brain": "Qwen4-35B-A3B", "coder": "separate coder"}


class CompareError(ValueError):
    """A comparison that can't start as asked; the message says why."""


def start(runner: Any, title: str, brief: str, coders: list[str], *, separate_available: bool) -> str:
    chosen = [name.strip().lower() for name in coders if name.strip()]
    if len(chosen) < 2:
        raise CompareError("Choose at least two coders to compare: glimmer, qwen4, or separate.")
    unknown = sorted(set(chosen) - set(CODERS))
    if unknown:
        raise CompareError(f"Unknown coders: {', '.join(unknown)}. Use glimmer, qwen4, or separate.")
    if "separate" in chosen and not separate_available:
        raise CompareError("No separate coder is set up: set models.coder in qwen.yaml (for example Cascade-3), "
                           "run `qwenbot models download coder`, then compare again.")
    if len(brief.split()) < 8:
        raise CompareError("Give the comparison a real brief (a few sentences), so each coder has work to do.")
    group = secrets.token_hex(3)
    for name in dict.fromkeys(chosen):
        role = CODERS[name]
        runner.queue(f"{title} ({LABELS[role]})", brief, coder=role, group=group)
    return group


def report(store: Store, group: str) -> dict[str, Any]:
    projects = store.group(group)
    if not projects:
        raise CompareError(f"There's no comparison called {group}.")
    rows = [_row(project) for project in projects]
    finished = all(project.status in ("done", "failed", "cancelled") for project in projects)
    return {"group": group, "brief": projects[0].brief, "finished": finished, "runs": rows,
            "markdown": _markdown(projects[0].brief, rows, finished)}


def _row(project: Project) -> dict[str, Any]:
    done, total = project.progress()
    end = project.finished or (time.time() if project.started else 0)
    minutes = round((end - project.started) / 60, 1) if project.started else 0.0
    attempts = sum(milestone.attempts for milestone in project.milestones)
    return {"id": project.id, "coder": LABELS.get(project.coder, project.coder or "Glimmer 1.5"),
            "status": project.status, "milestones": f"{done} of {total}", "attempts": attempts,
            "tokens": project.tokens, "minutes": minutes, "still_failing": project.error}


def _markdown(brief: str, rows: list[dict[str, Any]], finished: bool) -> str:
    lines = ["# Coder comparison", "", f"Brief: {brief}", "",
             "| Coder | Status | Milestones | Attempts | Tokens | Minutes | Failing at the end |",
             "| --- | --- | --- | --- | ---: | ---: | --- |"]
    for row in rows:
        lines.append(f"| {row['coder']} | {row['status']} | {row['milestones']} | {row['attempts']} | "
                     f"{row['tokens']:,} | {row['minutes']:g} | {row['still_failing'] or '-'} |")
    if not finished:
        lines += ["", "Some runs haven't finished yet; this report updates as they do."]
    return "\n".join(lines) + "\n"
