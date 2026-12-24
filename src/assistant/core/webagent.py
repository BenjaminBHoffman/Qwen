"""A browser agent, shared by the job applier and errands: on a local model through the model layer's tool calling
(Q-WEB1), or on Claude's browser use tool (Q-WEB2), with the same actions and the same rules.

A local model (``local/qwen4``, ``glimmer/muse-glimmer-1.5``, or a list of model references, tried in order) gets the
actions as OpenAI-style function tools (``LOCAL_TOOLS``) through ``LLM.stream``, which llama.cpp's server answers with
tool calls; it reads pages as text (``read_page``, ``get_page_text``), since the local models don't see images, so it
has no ``screenshot``. Each call runs on the same executor as Claude's, and its result goes back as a tool message.
A bare Claude model ID (``claude-opus-5-5``) runs Claude's browser use tool instead, as follows.

It follows Anthropic's documentation for the tool: one ``{"type": "browser_toolset_20260801"}`` entry in ``tools``
(no beta header); Claude answers with member ``tool_use`` blocks (``navigate``, ``read_page``, ``left_click``,
``type``, …) carrying ``"toolset_name": "browser"``; the executor runs them in order and answers every one with a
``tool_result`` echoing ``toolset_name``; after the first failure in a turn, the rest get exactly "Not executed: an
earlier action in this turn failed."

Guarantees, following the documentation's security considerations, with the specifics supplied by the caller:
- Placeholders, not values: the model sees the owner's details only as placeholders (``{{email}}``); typing and
  form input put the real values in at the moment of typing, and every page read, page text, and tab title sent
  back has them replaced by their placeholders again. Screenshots mask form values.
- Navigation: only http and https; a host outside the run's sites is refused, or, when ``approve_host`` is given,
  asked about once (a no refuses it); re-checked after every action, so a redirect elsewhere is undone. At most
  ``max_turns`` turns.
- Uploads: ``file_upload`` accepts only the paths in ``uploads``.
- Consequential clicks: a click whose label matches ``consequential`` first asks ``approve_click``; a no ends the run.
  Following a link to a web page is reading, and never asks (Q-WEB4); buttons, form controls, and script links act.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import ElementHandle, Page

from .llm import Tool, ToolCall, Turn
from .redact import scrub

TOOLSET = {"type": "browser_toolset_20260801", "configs": {"file_upload": {"enabled": True}}}
HALT = "Not executed: an earlier action in this turn failed."
MAX_TURNS = 40
INTERACTIVE = ("a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link], "
               "[role=checkbox], [role=radio], [role=combobox], h1, h2, h3")
_MASK = "input, textarea, select { -webkit-text-security: disc !important; color: transparent !important; " \
        "text-shadow: 0 0 0 #777 !important; }"
_OBJECT = "object"
LOCAL_TOOLS = (
    Tool("navigate", "Go to a web address, or \"back\", \"forward\", or \"reload\".",
         {"type": _OBJECT, "properties": {"url": {"type": "string"}}, "required": ["url"]}),
    Tool("read_page", "List the page's links, buttons, fields, and headings, each with a ref such as ref_3. Read it "
         "again after the page changes: refs from before are stale.", {"type": _OBJECT, "properties": {}}),
    Tool("find", "Like read_page, but only the elements whose words match the query.",
         {"type": _OBJECT, "properties": {"query": {"type": "string"}}, "required": ["query"]}),
    Tool("get_page_text", "The page's text, to read what it says.", {"type": _OBJECT, "properties": {}}),
    Tool("left_click", "Click an element, by its ref from read_page.",
         {"type": _OBJECT, "properties": {"ref": {"type": "string"}}, "required": ["ref"]}),
    Tool("form_input", "Set a field, by its ref: text, the label of an option to choose, or true or false for a "
         "checkbox.", {"type": _OBJECT, "properties": {"ref": {"type": "string"}, "value": {"type": "string"}},
                      "required": ["ref", "value"]}),
    Tool("type", "Type text where the cursor is.",
         {"type": _OBJECT, "properties": {"text": {"type": "string"}}, "required": ["text"]}),
    Tool("key", "Press keys, such as Enter, or Tab Tab.",
         {"type": _OBJECT, "properties": {"text": {"type": "string"}}, "required": ["text"]}),
    Tool("scroll", "Scroll the page up or down.",
         {"type": _OBJECT, "properties": {"direction": {"type": "string", "enum": ["up", "down"]},
                                          "amount": {"type": "integer"}}}),
    Tool("wait", "Wait for the page, for a few seconds (at most ten).",
         {"type": _OBJECT, "properties": {"seconds": {"type": "number"}}}),
)
UPLOAD_TOOL = Tool("file_upload", "Upload files to a file field, by its ref.",
                   {"type": _OBJECT, "properties": {"ref": {"type": "string"},
                                                    "paths": {"type": "array", "items": {"type": "string"}}},
                    "required": ["ref", "paths"]})
LOCAL_RULES = """\

How to work: call read_page first, and act on elements by the refs it gives; read the page again after it changes.
Type each placeholder exactly as it's written, braces and all. When the task is done, or you can't continue, answer
without calling a tool, in one or two sentences."""
_BY_REF = frozenset({"left_click", "form_input", "file_upload", "scroll_to"})


def is_local(model: str | Sequence[str]) -> bool:
    """Whether ``model`` is for the local loop (``local/qwen4``, any ``provider/name``, or a list of them), rather
    than a Claude model ID for its browser use tool (``claude-opus-5-5``)."""
    return not isinstance(model, str) or "/" in model


@dataclass
class AgentResult:
    """``gave_up``: the model answered without trying anything, or ran out of turns (a fallback may take over)."""

    completed: bool
    summary: str
    turns: int
    refused: list[str] = field(default_factory=list)
    declined: bool = False
    gave_up: bool = False


class WebAgent:
    def __init__(self, *, client: Any, model: str | Sequence[str], page: Page, url: str, system: str, first: str,
                 values: Mapping[str, str], consequential: re.Pattern[str], approve_click: Callable[[str], bool],
                 declined: str, approve_host: Callable[[str], bool] | None = None, uploads: Sequence[Path] = (),
                 done: Sequence[str] = (), max_turns: int = MAX_TURNS,
                 upload_rule: str = "Only these files can be uploaded: {files}.",
                 uploaded: str = "Uploaded the file.", llm: Any = None) -> None:
        self.client, self.model, self.page, self.url, self.llm = client, model, page, url, llm
        self.system, self.first, self.max_turns = system, first, max_turns
        self.host = (urlsplit(url).hostname or "").lower()
        self.hosts = {self.host}
        self.values = dict(values)
        self.consequential, self.approve_click, self.approve_host = consequential, approve_click, approve_host
        self.uploads = [Path(path).resolve() for path in uploads]
        self.done, self.declined_text = tuple(done), declined
        self.upload_rule, self.uploaded = upload_rule, uploaded
        self.refs: dict[str, ElementHandle] = {}
        self.refused: list[str] = []
        self.declined = False

    def run(self) -> AgentResult:
        if is_local(self.model):
            if self.llm is None:
                return AgentResult(False, "The browser's local model isn't available (no model layer).", 0)
            return self._run_local()
        system = self.system
        messages: list[dict[str, Any]] = [{"role": "user", "content": self.first}]
        for turn in range(1, self.max_turns + 1):
            response = self.client.messages.create(model=self.model, max_tokens=2048, system=system,
                                                   tools=[TOOLSET], messages=messages)
            calls = [block for block in response.content if getattr(block, "type", "") == "tool_use"]
            if getattr(response, "stop_reason", "") != "tool_use" or not calls:
                text = " ".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text")
                return AgentResult(self._confirmed(), self._redact(text.strip()), turn, self.refused,
                                   gave_up=turn == 1)
            messages.append({"role": "assistant", "content": [_plain(block) for block in response.content]})
            messages.append({"role": "user", "content": self._answer(calls)})
            if self.declined:
                return AgentResult(False, self.declined_text, turn, self.refused, declined=True)
        return AgentResult(self._confirmed(), f"Stopped after {self.max_turns} turns.", self.max_turns, self.refused,
                           gave_up=True)

    def _run_local(self) -> AgentResult:
        """The same run on a local model (Q-WEB1): tool calls through the model layer, results as tool messages."""
        tools = (*LOCAL_TOOLS, UPLOAD_TOOL) if self.uploads else LOCAL_TOOLS
        turns: list[Turn] = [Turn("user", self.first)]
        for turn in range(1, self.max_turns + 1):
            text, calls = "", ()
            for piece in self.llm.stream(self.model, system=self.system + LOCAL_RULES, turns=turns, tools=tools,
                                         step="browser", max_output_tokens=1024, timeout=180):
                text += piece.text
                if piece.calls:
                    calls = piece.calls
            if not calls:
                return AgentResult(self._confirmed(), self._redact(text.strip()), turn, self.refused,
                                   gave_up=turn == 1)
            turns.append(Turn("assistant", text, tuple(calls)))
            for call, result in zip(calls, self._answer_local(calls), strict=True):
                turns.append(Turn("tool", result, call_id=call.id))
            if self.declined:
                return AgentResult(False, self.declined_text, turn, self.refused, declined=True)
        return AgentResult(self._confirmed(), f"Stopped after {self.max_turns} turns.", self.max_turns, self.refused,
                           gave_up=True)

    def _answer_local(self, calls: Sequence[ToolCall]) -> list[str]:
        offered = {tool.name for tool in LOCAL_TOOLS} | ({UPLOAD_TOOL.name} if self.uploads else set())
        results, failed = [], False
        for call in calls:
            if failed:
                results.append(HALT)
                continue
            try:
                if call.name not in offered:
                    raise _Refused(f"{call.name} isn't one of the tools here.")
                results.append(_as_text(self._run(call.name, self._given(call.name, call.parsed()))))
                self._stay_on_site()
            except _Refused as exc:
                self.refused.append(str(exc))
                results.append(f"Error: {exc}")
                failed = True
            except Exception as exc:
                results.append(f"Error: {self._redact(str(exc))[:300]}")
                failed = True
        return results

    def _given(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """A local tool's arguments in the form the executor takes (Claude's)."""
        given = dict(arguments)
        if name in _BY_REF:
            given["target"] = {"ref": str(given.pop("ref", ""))}
        if name == "form_input" and str(given.get("value", "")).lower() in ("true", "false"):
            kind = str(self._ref(given["target"]).evaluate("e => (e.type || '').toLowerCase()"))
            if kind in ("checkbox", "radio"):
                given["value"] = str(given["value"]).lower() == "true"
        if name == "scroll":
            given = {"scroll_direction": given.get("direction", "down"), "scroll_amount": given.get("amount", 3)}
        if name == "wait":
            given = {"duration": given.get("seconds", 1)}
        return given

    def _answer(self, calls: Sequence[Any]) -> list[dict[str, Any]]:
        results = []
        failed = False
        for call in calls:
            result: dict[str, Any] = {"type": "tool_result", "tool_use_id": call.id, "toolset_name": "browser"}
            if getattr(call, "toolset_name", "browser") != "browser":
                result.update(content="Error: only the browser toolset is available.", is_error=True)
            elif failed:
                result.update(content=HALT, is_error=True)
            else:
                try:
                    result["content"] = self._run(call.name, dict(call.input or {}))
                    self._stay_on_site()
                except _Refused as exc:
                    self.refused.append(str(exc))
                    result.update(content=f"Error: {exc}", is_error=True)
                    failed = True
                except Exception as exc:
                    result.update(content=f"Error: {self._redact(str(exc))[:300]}", is_error=True)
                    failed = True
            results.append(result)
        return results

    def _run(self, name: str, given: dict[str, Any]) -> Any:
        if name == "navigate":
            return self._navigate(str(given.get("url", "")))
        if name in ("read_page", "find"):
            return self._read(str(given.get("query", "")) if name == "find" else "")
        if name == "get_page_text":
            return self._redact(self.page.inner_text("body"))[:50_000]
        if name == "screenshot":
            self.page.add_style_tag(content=_MASK)
            image = base64.b64encode(self.page.screenshot(type="png")).decode()
            return [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": image}},
                    {"type": "text", "text": "Screenshot captured; form values are masked."}]
        if name == "left_click":
            element = self._target(given.get("target") or {})
            label = self._label(element)
            if not self._reading(element) and self.consequential.search(label) and not self.approve_click(label):
                self.declined = True
                raise _Refused("The owner declined that step. Stop now and say so.")
            element.click()
            self.page.wait_for_load_state("domcontentloaded")
            return f"Clicked {label or 'the element'}."
        if name == "type":
            self.page.keyboard.type(self._fill(str(given.get("text", ""))))
            return "Typed."
        if name == "form_input":
            element = self._ref(given.get("target") or {})
            value = given.get("value")
            if isinstance(value, bool):
                element.set_checked(value)
            elif element.evaluate("e => e.tagName") == "SELECT":
                element.select_option(label=self._fill(str(value)))
            else:
                element.fill(self._fill(str(value)))
            return "Set the field."
        if name == "key":
            for chord in str(given.get("text", "")).split():
                self.page.keyboard.press(chord)
            return "Pressed."
        if name == "file_upload":
            element = self._ref(given.get("target") or {})
            paths = [Path(p).resolve() for p in given.get("paths") or []]
            if not self.uploads or not paths or any(path not in self.uploads for path in paths):
                allowed = ", ".join(str(path) for path in self.uploads) or "nothing"
                raise _Refused(self.upload_rule.format(files=allowed))
            element.set_input_files([str(path) for path in paths])
            return self.uploaded
        if name in ("scroll", "scroll_to"):
            if name == "scroll_to":
                self._ref(given.get("target") or {}).scroll_into_view_if_needed()
            else:
                self.page.mouse.wheel(0, 300 * int(given.get("scroll_amount", 3)) *
                                      (-1 if given.get("scroll_direction") == "up" else 1))
            return "Scrolled."
        if name == "wait":
            self.page.wait_for_timeout(min(float(given.get("duration", 1)), 10) * 1000)
            return "Waited."
        raise _Refused(f"{name} is not enabled in this environment.")

    def _navigate(self, url: str) -> list[dict[str, Any]]:
        if url in ("back", "forward", "reload"):
            {"back": self.page.go_back, "forward": self.page.go_forward, "reload": self.page.reload}[url]()
        else:
            target = url if "://" in url else f"https://{url}"
            parts = urlsplit(target)
            if parts.scheme not in ("http", "https"):
                raise _Refused("Navigation refused. Only http and https URLs are allowed.")
            if not self._allowed((parts.hostname or "").lower()):
                raise _Refused(f"Navigation refused. Only {', '.join(sorted(self.hosts))} is allowed in this run.")
            self.page.goto(target, wait_until="domcontentloaded")
        self.refs = {}
        title = re.sub(r"[\x00-\x1f\u2028\u2029]", " ", self._redact(self.page.title()))[:200]
        return [{"type": "text", "text": f"Navigated to {self.page.url}"},
                {"type": "browser_state", "tabs": [{"tab_id": "tab-1", "title": title, "url": self.page.url[:4096],
                                                    "active": True}]}]

    def _read(self, query: str) -> str:
        handles = self.page.query_selector_all(INTERACTIVE)
        self.refs = {}
        lines = []
        wanted = set(query.lower().split())
        for index, handle in enumerate(handles, start=1):
            if not handle.is_visible():
                continue
            role, name, value = handle.evaluate(_DESCRIBE)
            line = f'{role} "{self._redact(name)}"' + (f' value="{self._redact(value)}"' if value else "")
            if wanted and not wanted & set(line.lower().split()):
                continue
            self.refs[f"ref_{index}"] = handle
            lines.append(f"{line} [ref_{index}]")
        text = "\n".join(lines[:400]) or "The page has no interactive elements."
        return text[:50_000]

    def _target(self, target: Mapping[str, Any]) -> ElementHandle:
        if target.get("type") == "coordinate":
            handle = self.page.evaluate_handle("([x, y]) => document.elementFromPoint(x, y)",
                                               [int(target.get("x", 0)), int(target.get("y", 0))]).as_element()
            if handle is None:
                raise _Refused("Nothing is at that point on the page.")
            return handle
        return self._ref(target)

    def _ref(self, target: Mapping[str, Any]) -> ElementHandle:
        ref = str(target.get("ref", ""))
        handle = self.refs.get(ref)
        if handle is None:
            raise _Refused(f"{ref} is stale or not found on the current page. Re-read the page to get fresh "
                           "references.")
        return handle

    def _reading(self, element: ElementHandle) -> bool:
        """A link to a web page only reads (Q-WEB4): following it never asks, though the host rules still hold.
        Buttons, form controls, and script links act, so a consequential one asks first."""
        found = element.evaluate("e => [e.tagName, e.getAttribute('role') || '', e.href || '']")
        tag, role, href = (str(part) for part in found)
        return tag == "A" and role in ("", "link") and href.startswith(("http://", "https://"))

    def _label(self, element: ElementHandle) -> str:
        return self._redact(" ".join(str(element.evaluate(_DESCRIBE)[1]).split()))

    def _fill(self, text: str) -> str:
        return re.sub(r"\{\{([A-Za-z0-9_.]+)\}\}", lambda m: self.values.get(m.group(1), m.group(0)), text)

    def _redact(self, text: str) -> str:
        for name, value in sorted(self.values.items(), key=lambda item: -len(item[1])):
            text = re.sub(re.escape(value), "{{" + name + "}}", text, flags=re.IGNORECASE)
        return scrub(text)

    def _allowed(self, host: str) -> bool:
        if host in self.hosts:
            return True
        if self.approve_host is not None and host and self.approve_host(host):
            self.hosts.add(host)
            return True
        return False

    def _stay_on_site(self) -> None:
        host = (urlsplit(self.page.url).hostname or "").lower()
        if host and not self._allowed(host):
            self.page.go_back()
            raise _Refused(f"That led off {self.host}, so I went back.")

    def _confirmed(self) -> bool:
        try:
            body = self.page.inner_text("body").casefold()
        except Exception:
            return False
        return any(marker in body for marker in self.done)


class _Refused(Exception):
    pass


def _as_text(result: Any) -> str:
    """An executor's result as a tool message's text: its text parts, and where the page is now."""
    if isinstance(result, str):
        return result
    parts = []
    for block in result if isinstance(result, list) else [result]:
        if isinstance(block, Mapping) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        elif isinstance(block, Mapping) and block.get("type") == "browser_state":
            for tab in block.get("tabs") or []:
                parts.append(f"The page is now \"{tab.get('title', '')}\".")
    return " ".join(parts) or "Done."


def _plain(block: Any) -> dict[str, Any]:
    if getattr(block, "type", "") == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": dict(block.input or {}),
                "toolset_name": getattr(block, "toolset_name", "browser")}
    return {"type": "text", "text": getattr(block, "text", "")}


_DESCRIBE = """e => {
  const tag = e.tagName.toLowerCase(), type = (e.getAttribute("type") || "").toLowerCase();
  const role = e.getAttribute("role") || ({a: "link", button: "button", select: "combobox", textarea: "textbox",
    h1: "heading", h2: "heading", h3: "heading"}[tag]) || (tag === "input" ? ({checkbox: "checkbox", radio: "radio",
    file: "file input", submit: "button"}[type] || "textbox") : tag);
  const byFor = e.id ? document.querySelector(`label[for="${CSS.escape(e.id)}"]`) : null;
  const name = e.getAttribute("aria-label") || (byFor && byFor.textContent) || (e.closest("label") &&
    e.closest("label").textContent) || e.getAttribute("placeholder") || e.textContent || e.value || "";
  let value = "";
  if (tag === "select") value = e.selectedOptions.length ? e.selectedOptions[0].textContent : "";
  else if (type === "checkbox" || type === "radio") value = e.checked ? "checked" : "";
  else if (tag === "input" || tag === "textarea") value = type === "file" ? (e.files.length ? "a file" : "") : e.value;
  return [role, name.replace(/\\s+/g, " ").trim().slice(0, 200), String(value).slice(0, 200)];
}"""
