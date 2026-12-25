"""The coding core (Nemotron-Labs Cascade-3): implements one milestone in the workbench with tools, until the
milestone's acceptance command passes or its turns run out.

Guarantees:
- Every tool call is carried out by code against the workspace (agents/workspace.py), logged to the project's step
  log, and answered to the model with the real result, trimmed. A call with bad arguments gets an error the model
  can act on; nothing raises out of a tool.
- ``done`` is only a claim: the orchestrator runs the acceptance command itself and reviews the diff before the
  milestone counts (orchestrator.py).
- Older tool results are shortened once the conversation grows past ``context_chars``, newest kept whole, so a
  long milestone stays within the model's context.
- A model that answers with words instead of tools is reminded once per occurrence; three such answers in a row end
  the attempt as blocked.
"""

from __future__ import annotations

import json
import logging
import shlex
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from . import prompts
from .workspace import WorkspaceError, trim

log = logging.getLogger(__name__)


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description,
                                             "parameters": {"type": "object", "properties": properties,
                                                            "required": required}}}


TOOLS = [
    _tool("run", "Run a shell command in the project folder (bash). Returns the exit code and output.",
          {"command": {"type": "string"},
           "timeout": {"type": "integer", "description": "seconds, default 300; up to 14400 for long builds"}},
          ["command"]),
    _tool("read_file", "Read a text file in the project.", {"path": {"type": "string"}}, ["path"]),
    _tool("write_file", "Create or replace a whole text file in the project.",
          {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _tool("edit_file", "Replace one exact, unique piece of text in a file with new text.",
          {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
          ["path", "old", "new"]),
    _tool("list_files", "List the project's files (skips .git, node_modules, virtualenvs).",
          {"path": {"type": "string"}, "depth": {"type": "integer"}}, []),
    _tool("search", "Search the project's files for a regular expression (grep -rn).",
          {"pattern": {"type": "string"}, "path": {"type": "string"}}, ["pattern"]),
    _tool("search_web", "Search the web: documentation, error messages, package versions. Returns results and the "
                        "text of the top pages.", {"query": {"type": "string"}}, ["query"]),
    _tool("read_page", "Read one public web page as text (documentation, a changelog, an issue).",
          {"url": {"type": "string"}}, ["url"]),
    _tool("done", "Finish this milestone: complete=true only after the acceptance command passed.",
          {"summary": {"type": "string"}, "complete": {"type": "boolean"}}, ["summary", "complete"]),
]


class Client(Protocol):
    def chat(self, role: str, messages: Any, **options: Any) -> Any: ...


class WorkspaceLike(Protocol):
    root: str

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None) -> tuple[int, str]: ...

    def read(self, path: str) -> str: ...

    def write(self, path: str, content: str) -> None: ...

    def listing(self, path: str = "", depth: int = 2) -> str: ...


@dataclass
class Attempt:
    complete: bool
    summary: str
    turns: int


class Coder:
    context_chars = 160_000

    def __init__(self, client: Client, log_step: Callable[[str, str, str], None], *, turns: int = 60,
                 command_timeout: int = 300, role: str = "coder", rules: Sequence[str] = (),
                 lookup: Any = None) -> None:
        self.client, self.log_step = client, log_step
        self.turns, self.command_timeout, self.role = turns, command_timeout, role
        self.system = prompts.with_rules(prompts.CODER, list(rules), prompts.PROJECT_RULES)
        self.lookup = lookup  # lookup.Lookup: the web, from the Mac

    def attempt(self, workspace: WorkspaceLike, *, project: str, design: str, milestone: dict[str, Any],
                feedback: str = "", done_before: str = "", stop: threading.Event | None = None) -> Attempt:
        acceptance = milestone.get("acceptance") or {}
        task = (f"Project: {project}\n\n<design>\n{design[:12000]}\n</design>\n\n"
                + (f"Milestones already done:\n{done_before}\n\n" if done_before else "")
                + f"Your milestone: {milestone['title']}\n{milestone['goal']}\n\n"
                f"Acceptance command (must exit 0): {acceptance.get('command', '')}\n"
                f"It means: {acceptance.get('description', '')}\n"
                + (f"\nReviewer feedback on your previous attempt, address all of it:\n{feedback}\n"
                   if feedback else "")
                + "\nStart by looking at what's in the project folder.")
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system},
                                          {"role": "user", "content": task}]
        idle = 0
        for turn in range(1, self.turns + 1):
            if stop is not None and stop.is_set():
                return Attempt(False, "Stopped.", turn)
            self._compact(messages)
            reply = self.client.chat(self.role, messages, tools=TOOLS, purpose=f"coding {project}", stop=stop)
            messages.append(reply.assistant_message())
            if not reply.tool_calls:
                idle += 1
                if idle >= 3:
                    return Attempt(False, reply.content.strip()[:500] or "The coder stopped using its tools.", turn)
                messages.append({"role": "user", "content": "Use the tools to do the work; call done when the "
                                                            "acceptance command passes."})
                continue
            idle = 0
            for call in reply.tool_calls:
                if call.name == "done":
                    complete = bool(call.arguments.get("complete"))
                    summary = str(call.arguments.get("summary") or "").strip()
                    self.log_step("done", f"{'Done' if complete else 'Blocked'}: {summary[:200]}", summary)
                    return Attempt(complete, summary, turn)
                result = self._execute(workspace, call)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        return Attempt(False, f"Ran out of turns ({self.turns}) before the milestone passed.", self.turns)

    def _execute(self, workspace: WorkspaceLike, call: Any) -> str:
        if call.error:
            return f"Error: {call.error} Send the arguments as a JSON object."
        args = call.arguments
        try:
            if call.name == "run":
                command = str(args.get("command") or "").strip()
                if not command:
                    return "Error: command is empty."
                code, output = workspace.run(command, timeout=int(args.get("timeout") or self.command_timeout))
                self.log_step("run", f"$ {command[:160]} -> exit {code}", trim(output))
                return f"exit code {code}\n{trim(output)}"
            if call.name == "read_file":
                content = workspace.read(str(args["path"]))
                self.log_step("read", f"read {args['path']}", "")
                return trim(content)
            if call.name == "write_file":
                workspace.write(str(args["path"]), str(args.get("content") or ""))
                self.log_step("write", f"wrote {args['path']} ({len(str(args.get('content') or ''))} chars)", "")
                return f"Wrote {args['path']}."
            if call.name == "edit_file":
                path, old, new = str(args["path"]), str(args.get("old") or ""), str(args.get("new") or "")
                content = workspace.read(path)
                count = content.count(old) if old else 0
                if count != 1:
                    return (f"Error: the text to replace appears {count} times in {path}; it must appear exactly "
                            "once. Read the file and give a longer, exact piece.")
                workspace.write(path, content.replace(old, new, 1))
                self.log_step("edit", f"edited {path}", "")
                return f"Edited {path}."
            if call.name == "list_files":
                return workspace.listing(str(args.get("path") or ""), int(args.get("depth") or 2))
            if call.name == "search":
                where = shlex.quote(str(args.get("path") or "."))
                code, output = workspace.run(
                    f"grep -rnE --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=.venv "
                    f"-e {shlex.quote(str(args['pattern']))} {where} | head -200", timeout=60)
                return trim(output) or "No matches."
            if call.name in ("search_web", "read_page"):
                if self.lookup is None:
                    return "Error: the web isn't available here."
                found = (self.lookup.search(str(args["query"])) if call.name == "search_web"
                         else self.lookup.read(str(args["url"])))
                self.log_step("web", f"{call.name} {str(args.get('query') or args.get('url'))[:120]}", "")
                return trim(found)
            return f"Error: there's no tool called {call.name}."
        except KeyError as exc:
            return f"Error: missing argument {exc}."
        except (FileNotFoundError, WorkspaceError, ValueError) as exc:
            return f"Error: {exc}"
        except Exception as exc:
            log.exception("A coder tool failed")
            return f"Error: the {call.name} tool failed ({exc.__class__.__name__}); try another way."

    def _compact(self, messages: list[dict[str, Any]]) -> None:
        total = sum(len(json.dumps(m)) for m in messages)
        if total <= self.context_chars:
            return
        tools = [m for m in messages if m.get("role") == "tool"]
        for message in tools[:-6]:
            if total <= self.context_chars * 0.7:
                break
            before = len(message["content"])
            if before > 400:
                message["content"] = message["content"][:200] + "\n[older output shortened]\n" + \
                    message["content"][-150:]
                total -= before - len(message["content"])
