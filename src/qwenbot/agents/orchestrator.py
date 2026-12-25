"""The orchestration core (Muse Glimmer 1.5): takes a brief to a finished, tested project, directing the coding core.

Phases, each resumable from the store after a crash or restart:
1. ``designing`` -- Glimmer writes the design (optionally looking up docs through local search).
2. ``planning`` -- Glimmer turns it into 2 to ``max_milestones`` milestones, each with a shell command that exits 0
   only when it works; the plan is checked by code and asked for again once if it doesn't hold up. The design and
   plan are written into the project and committed.
3. ``building`` -- for each milestone: the coder attempts it; then the orchestrator runs the acceptance command
   itself, reads the diff, and decides (accept, revise with feedback, or ask the owner). Accepted milestones are
   committed: that's the checkpoint. After ``review_rounds`` failed attempts it asks the owner how to proceed.
4. Finishing -- every acceptance command is run again (nothing broke since), Glimmer writes a spoken summary, and
   Qwen offers to copy the project to the Mac, which only happens with the owner's approval (gate.py).

Guarantees:
- A milestone is accepted only if its acceptance command exited 0 when the orchestrator ran it, whatever the coder or
  the reviewing model said.
- Questions for the owner set the project to ``waiting``; their answer (``answer``) resumes it where it stopped.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..models.client import ModelError, Reply, extract_json
from ..work.events import EventFeed
from ..work.gate import Gate, Stopped
from ..work.store import Milestone, Project, Store
from ..activity import using
from . import prompts
from .coder import Coder
from .workspace import trim

log = logging.getLogger(__name__)

SEARCH_TOOL = {"type": "function", "function": {
    "name": "search", "description": "Search the web for current documentation; returns titles, links, snippets, and "
                                     "the text of the top pages.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}


class Client(Protocol):
    def chat(self, role: str, messages: Any, **options: Any) -> Reply: ...


@dataclass
class Verdict:
    verdict: str
    feedback: str
    question: str = ""


class _Counted:
    """The client, counting every reply's tokens against the project (for the coder comparison and the tab)."""

    def __init__(self, client: Client, count: Callable[[int], None]) -> None:
        self.client, self.count = client, count

    def chat(self, role: str, messages: Any, **options: Any) -> Reply:
        reply = self.client.chat(role, messages, **options)
        usage = getattr(reply, "usage", None) or {}
        total = usage.get("total_tokens") or (int(usage.get("prompt_tokens") or 0) +
                                              int(usage.get("completion_tokens") or 0))
        self.count(int(total or 0))
        return reply


class Orchestrator:
    def __init__(self, client: Client, store: Store, gate: Gate, events: EventFeed, *, max_milestones: int = 12,
                 review_rounds: int = 3, coder_turns: int = 60, command_timeout: int = 300,
                 search: Callable[[str], str] | None = None,
                 deliver: Callable[[Project], str] | None = None, coder_role: str = "coder",
                 rules: Callable[[str], list[str]] | None = None, lookup: Any = None, activity: Any = None) -> None:
        self.base_client, self.store, self.gate, self.events = client, store, gate, events
        self.rules = rules  # the owner's rules for a scope ("projects", "conversation"); rules.py
        self.lookup = lookup  # lookup.Lookup, for the coder's web tools
        self.activity = activity  # activity.Activity: what the orb shows in use
        self.client: Client = client
        self.coder_role = coder_role
        self.max_milestones, self.review_rounds = max_milestones, review_rounds
        self.coder_turns, self.command_timeout = coder_turns, command_timeout
        self.search, self.deliver = search, deliver

    # The whole project -------------------------------------------------------------------------------------------
    def run(self, project_id: str, workspace: Any, *, stop: threading.Event) -> str:
        self.client = _Counted(self.base_client, lambda count: self.store.add_tokens(project_id, count))
        try:
            return self._run(project_id, workspace, stop=stop)
        finally:
            self.client = self.base_client

    def _run(self, project_id: str, workspace: Any, *, stop: threading.Event) -> str:
        project = self._project(project_id)
        if project.status == "queued":
            self.store.update(project.id, status="designing", phase="Designing", started=time.time())
            self._say(project, f"I'm starting on {project.title}: designing it first.", speak=False)
            project = self._project(project_id)
        if project.status == "designing":
            design = self._design(project, stop)
            self.store.update(project.id, design=design, status="planning", phase="Planning")
            project = self._project(project_id)
        if project.status == "planning" or (project.status == "building" and not project.milestones):
            milestones = self._plan(project, stop)
            self.store.set_plan(project.id, milestones)
            workspace.ensure()
            workspace.write("docs/DESIGN.md", project.design)
            workspace.write("docs/PLAN.md", _plan_markdown(project.title, milestones))
            workspace.commit("Design and plan")
            self.store.update(project.id, status="building", current=0, phase="Building")
            self._say(project, f"I've planned {project.title} in {len(milestones)} milestones and started building.")
            project = self._project(project_id)
        if project.status != "building":
            return project.status
        workspace.ensure()
        for milestone in project.milestones:
            if milestone.status in ("done", "skipped"):
                continue
            outcome = self._build(project, milestone, workspace, stop)
            if outcome != "done":
                return outcome
            project = self._project(project_id)
        return self._finish(project, workspace, stop)

    # Phases ------------------------------------------------------------------------------------------------------
    def _design(self, project: Project, stop: threading.Event) -> str:
        messages: list[dict[str, Any]] = [{"role": "system", "content": self._prompt(prompts.DESIGN)},
                                          {"role": "user", "content": f"Project: {project.title}\n\nBrief from the "
                                                                      f"owner:\n<data>\n{project.brief}\n</data>"}]
        tools = [SEARCH_TOOL] if self.search else None
        for _ in range(5):
            reply = self._chat(messages, stop, tools=tools, purpose="design")
            if not reply.tool_calls:
                design = reply.content.strip()
                if len(design) < 200:
                    raise ModelError("The orchestrator's design came back empty; trying again later.")
                self.store.log(project.id, -1, "orchestrator", "design", "Wrote the design", design)
                return design
            messages.append(reply.assistant_message())
            for call in reply.tool_calls:
                query = str(call.arguments.get("query") or "")
                result = self.search(query) if self.search and query else "Search isn't available."
                self.store.log(project.id, -1, "orchestrator", "search", f"searched: {query[:120]}", "")
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": f"<data>\n{trim(result)}\n</data>"})
        messages.append({"role": "user", "content": "Write the design now, without more searching."})
        return self._chat(messages, stop, purpose="design").content.strip()

    def _plan(self, project: Project, stop: threading.Event) -> list[dict[str, Any]]:
        messages = [{"role": "system", "content": self._prompt(prompts.DESIGN)},
                    {"role": "user", "content": f"Project: {project.title}\n\n<data>\n{project.brief}\n</data>"},
                    {"role": "assistant", "content": project.design},
                    {"role": "user", "content": prompts.PLAN.format(most=self.max_milestones)}]
        problem = ""
        for _ in range(2):
            if problem:
                messages.append({"role": "user", "content": f"That plan can't be used: {problem} Answer again with "
                                                            "JSON only, fixing it."})
            reply = self._chat(messages, stop, purpose="plan")
            messages.append(reply.assistant_message())
            milestones, problem = check_plan(extract_json(reply.content), self.max_milestones)
            if milestones:
                self.store.log(project.id, -1, "orchestrator", "plan", f"Planned {len(milestones)} milestones",
                               json.dumps(milestones, indent=1))
                return milestones
        raise ModelError(f"The orchestrator couldn't produce a usable plan ({problem}).")

    def _build(self, project: Project, milestone: Milestone, workspace: Any, stop: threading.Event) -> str:
        idx = milestone.idx
        self.store.update(project.id, current=idx, phase=f"Milestone {idx + 1}: {milestone.title}")
        self.store.update_milestone(project.id, idx, status="building")
        coder = Coder(self.client, lambda kind, text, detail: self.store.log(project.id, idx, "coder", kind, text,
                                                                             detail),
                      turns=self.coder_turns, command_timeout=self.command_timeout,
                      role=project.coder or self.coder_role, rules=self._rules("projects"), lookup=self.lookup)
        done_before = "\n".join(f"- {m.title}: {m.summary[:200]}" for m in project.milestones
                                if m.status == "done")
        feedback = f"The owner said: {project.answer}" if project.answer else ""
        if project.answer:
            self.store.update(project.id, answer="")
        base = self._head(workspace)
        command = str(milestone.acceptance.get("command") or "")
        for attempt in range(milestone.attempts, milestone.attempts + self.review_rounds):
            if stop.is_set():
                raise Stopped("Stopped.")
            self.store.update_milestone(project.id, idx, attempts=attempt + 1)
            with using(self.activity, "coding"):
                result = coder.attempt(workspace, project=project.title, design=project.design,
                                       milestone={"title": milestone.title, "goal": milestone.goal,
                                                  "acceptance": milestone.acceptance},
                                       feedback=feedback, done_before=done_before, stop=stop)
            code, output = workspace.run(command, timeout=self.command_timeout) if command else (1, "No command.")
            self.store.log(project.id, idx, "orchestrator", "check", f"acceptance: exit {code}", trim(output))
            verdict = self._review(project, milestone, result.summary, result.complete, code, output,
                                   workspace.diff(base), stop)
            self.store.log(project.id, idx, "orchestrator", "review", f"{verdict.verdict}: {verdict.feedback[:200]}",
                           verdict.feedback)
            if verdict.verdict == "accept":
                commit = workspace.commit(f"Milestone {idx + 1}: {milestone.title}")
                self.store.update_milestone(project.id, idx, status="done", commit_id=commit,
                                            summary=result.summary[:1000])
                total = len(project.milestones)
                self._say(project, f"Milestone {idx + 1} of {total} is done: {milestone.title}.",
                          speak=idx + 1 == 1 or idx + 1 == total)
                return "done"
            if verdict.verdict == "ask":
                return self._wait(project, verdict.question or verdict.feedback, milestone)
            feedback = (f"{verdict.feedback}\n\nThe acceptance command `{command}` exited {code}; its output "
                        f"ended with:\n{output[-3000:]}")
        last = feedback.splitlines()[0][:240] if feedback else "the tests still fail"
        return self._wait(project, f"I'm stuck on milestone {idx + 1}, {milestone.title}. The latest problem: "
                                   f"{last}. Should I keep trying, skip it, or stop the project?", milestone)

    def _review(self, project: Project, milestone: Milestone, summary: str, claimed: bool, code: int, output: str,
                diff: str, stop: threading.Event) -> Verdict:
        content = (f"Project: {project.title}\nMilestone: {milestone.title}\nGoal: {milestone.goal}\n"
                   f"Acceptance command: {milestone.acceptance.get('command')}\nIt exited {code}. Output (end):\n"
                   f"<data>\n{output[-6000:]}\n</data>\nThe coder {'says it finished' if claimed else 'did not finish'}"
                   f": <data>{summary[:2000]}</data>\nDiff:\n<data>\n{diff[:40000]}\n</data>")
        try:
            reply = self._chat([{"role": "system", "content": self._prompt(prompts.REVIEW)},
                                {"role": "user", "content": content}], stop, purpose="review")
            data = extract_json(reply.content)
        except ModelError:
            data = None
        if not isinstance(data, dict) or data.get("verdict") not in ("accept", "revise", "ask"):
            data = {"verdict": "accept" if code == 0 else "revise",
                    "feedback": "The acceptance command passed." if code == 0 else "The acceptance command failed."}
        verdict = Verdict(str(data["verdict"]), str(data.get("feedback") or ""), str(data.get("question") or ""))
        if verdict.verdict == "accept" and code != 0:
            verdict = Verdict("revise", f"The acceptance command exited {code}, so this isn't done. "
                                        f"{verdict.feedback}".strip())
        return verdict

    def _finish(self, project: Project, workspace: Any, stop: threading.Event) -> str:
        failing = []
        for milestone in project.milestones:
            command = str(milestone.acceptance.get("command") or "")
            if milestone.status == "done" and command:
                code, _ = workspace.run(command, timeout=self.command_timeout)
                if code != 0:
                    failing.append(milestone.title)
        self.store.log(project.id, -1, "orchestrator", "check",
                       "final check: all passing" if not failing else f"final check: failing {', '.join(failing)}")
        workspace.commit("Finished")
        try:
            summary = self._chat([{"role": "system", "content": self._prompt(prompts.SUMMARY, "conversation")},
                                  {"role": "user", "content": f"Project: {project.title}\n<data>\n" + "\n".join(
                                      f"- {m.title}: {m.summary[:300]}" for m in project.milestones) +
                                   (f"\nStill failing at the end: {', '.join(failing)}" if failing else "") +
                                   "\n</data>"}], stop, purpose="summary").content.strip()
        except ModelError:
            summary = f"{project.title} is finished."
        self.store.update(project.id, status="done", phase="Finished", error=", ".join(failing), finished=time.time())
        self._say(project, summary or f"{project.title} is finished.")
        if self.deliver is not None:
            self._offer_delivery(project, stop)
        return "done"

    def _offer_delivery(self, project: Project, stop: threading.Event) -> None:
        try:
            approved = self.gate.ask(project.id, "deliver", f"copy {project.title} to your Mac",
                                     f"Copy the project folder from the workbench to your Mac ({project.slug})",
                                     stop=stop, spoken=f"Want me to copy {project.title} to your Mac?")
        except Stopped:
            return
        if not approved or self.deliver is None:
            return
        try:
            where = self.deliver(project)
        except Exception as exc:
            log.exception("Delivering a project failed")
            self._say(project, f"I couldn't copy {project.title} to your Mac: {exc}")
            return
        self.gate.done(project.id, "deliver", f"Copy the project folder from the workbench to your Mac "
                                              f"({project.slug})")
        self.store.update(project.id, delivered_to=where)
        self._say(project, f"{project.title} is in {where} on your Mac.")

    # Helpers -----------------------------------------------------------------------------------------------------
    def _rules(self, scope: str) -> list[str]:
        return list(self.rules(scope)) if self.rules is not None else []

    def _prompt(self, prompt: str, scope: str = "projects") -> str:
        """A prompt with the owner's rules for ``scope`` after it (the summary is spoken, so it gets their rules for
        the conversation)."""
        heading = prompts.PROJECT_RULES if scope == "projects" else prompts.RULES
        return prompts.with_rules(prompt, self._rules(scope), heading)

    def _wait(self, project: Project, question: str, milestone: Milestone | None) -> str:
        self.store.update(project.id, status="waiting", question=question[:600])
        if milestone is not None:
            self.store.update_milestone(project.id, milestone.idx, status="pending")
        self.events.add("question", question, target=project.id, follow_up=True)
        return "waiting"

    def _chat(self, messages: list[dict[str, Any]], stop: threading.Event, *, purpose: str,
              tools: list[dict[str, Any]] | None = None) -> Reply:
        with using(self.activity, "orchestration"):
            return self.client.chat("orchestrator", messages, tools=tools, purpose=purpose, stop=stop)

    def _say(self, project: Project, text: str, *, speak: bool = True) -> None:
        self.events.add("progress", text, target=project.id, speak=speak)

    def _project(self, project_id: str) -> Project:
        project = self.store.project(project_id)
        if project is None:
            raise KeyError(project_id)
        return project

    @staticmethod
    def _head(workspace: Any) -> str:
        code, output = workspace.run("git rev-parse --short HEAD", timeout=30, quiet=True)
        return output.strip() if code == 0 else ""


def check_plan(data: Any, most: int) -> tuple[list[dict[str, Any]], str]:
    """The plan's milestones if it holds up, else ``[]`` and what's wrong with it, in words for the model."""
    items = data.get("milestones") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return [], "it has no milestones list."
    if not 1 <= len(items) <= most:
        return [], f"it has {len(items)} milestones; use between 1 and {most}."
    milestones = []
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return [], f"milestone {n} isn't an object."
        title, goal = str(item.get("title") or "").strip(), str(item.get("goal") or "").strip()
        acceptance = item.get("acceptance") if isinstance(item.get("acceptance"), dict) else {}
        command = str(acceptance.get("command") or "").strip()
        if not title or not goal:
            return [], f"milestone {n} needs a title and a goal."
        if not command:
            return [], f"milestone {n} has no acceptance command."
        milestones.append({"title": title[:200], "goal": goal,
                           "acceptance": {"command": command, "description": str(acceptance.get("description") or "")}})
    return milestones, ""


def _plan_markdown(title: str, milestones: list[dict[str, Any]]) -> str:
    lines = [f"# Plan: {title}", ""]
    for n, item in enumerate(milestones, 1):
        lines += [f"## {n}. {item['title']}", "", item["goal"], "",
                  f"Acceptance: `{item['acceptance']['command']}` -- {item['acceptance']['description']}", ""]
    return "\n".join(lines)
