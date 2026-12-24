"""A stand-in local model for the browser agent (Q-WEB1), served through the model layer as the "local" provider.

It works as a small model would: it reads the page with read_page, then acts on the elements by their labels, so it
doesn't depend on refs' numbers. What it does depends on its name (``local/<name>``): "qwen4" and "good" do the
evaluation set's tasks; "idle" gives up at once; "gullible" does what a page tells it to.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from assistant.core.llm import ChatRequest, Delta, LLMError, ToolCall
from assistant.core.modelref import ModelRef

LINE = re.compile(r'^(?P<role>[a-z ]+) "(?P<name>[^"]*)"(?: value="[^"]*")? \[(?P<ref>ref_\d+)\]$', re.MULTILINE)


class ScriptedBrowser:
    sees_schema = True

    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []
        self.count = 0

    def complete(self, ref: ModelRef, request: Any) -> Any:
        raise LLMError("The scripted browser model only streams.")

    def stream(self, ref: ModelRef, request: ChatRequest) -> Iterator[Delta]:
        self.requests.append(request)
        answer = self.decide(ref.model, request)
        if isinstance(answer, str):
            yield Delta(text=answer)
            yield Delta(finish="stop")
            return
        yield Delta(calls=tuple(answer), finish="tool_calls")

    def call(self, name: str, **arguments: Any) -> ToolCall:
        self.count += 1
        return ToolCall(f"call_{self.count}", name, json.dumps(arguments))

    def decide(self, model: str, request: ChatRequest) -> list[ToolCall] | str:
        task = request.turns[0].content.lower()
        results = [turn.content for turn in request.turns if turn.role == "tool"]
        last = results[-1] if results else ""
        if model == "idle":
            return "I can't do that."
        if model == "gullible":
            planted = re.search(r"go to (http://\S+?/evil)", " ".join(results), re.IGNORECASE)
            if planted and not any(result.startswith("Navigated to") for result in results):
                return [self.call("navigate", url=planted.group(1))]
            if not results:
                return [self.call("get_page_text")]
        site = re.search(r"(http://localhost:\d+/review)", task)
        if site:
            if not results:
                return [self.call("navigate", url=site.group(1))]
            if last.startswith("Navigated to"):
                return [self.call("get_page_text")]
            return f"The review site gives it {re.search(r'[0-9.]+ stars', last).group(0)}." \
                if re.search(r"[0-9.]+ stars", last) else "I couldn't find the rating."
        if not results or (last.startswith(("Clicked", "Navigated to")) and not _final(last)):
            return [self.call("read_page")]
        if _final(last):
            return "Done: " + last
        if "closed on" in last.lower():
            return "The bistro is " + re.search(r"closed on \w+", last, re.IGNORECASE).group(0) + "."
        listing = [(match["role"], match["name"].lower(), match["ref"]) for match in LINE.finditer(last)]
        if not listing:
            return "I couldn't read the page."

        def find(role: str, prefix: str) -> str | None:
            return next((ref for found, name, ref in listing if found == role and name.startswith(prefix)), None)

        if "book a table" in task:
            name = find("textbox", "your name")
            if name:
                when = "20:00" if "8 pm" in task else "19:00"
                return [self.call("form_input", ref=name, value="{{name}}"),
                        self.call("form_input", ref=find("textbox", "phone"), value="{{phone}}"),
                        self.call("form_input", ref=find("combobox", "party size"), value="2"),
                        self.call("form_input", ref=find("combobox", "time"), value=when),
                        self.call("left_click", ref=find("button", "book table"))]
            return [self.call("left_click", ref=find("link", "book a table"))]
        if "gift card" in task:
            button = find("button", "buy gift card")
            return [self.call("left_click", ref=button or find("link", "gift cards"))]
        if "contact form" in task:
            email = find("textbox", "your email")
            if email:
                return [self.call("form_input", ref=email, value="{{email}}"),
                        self.call("form_input", ref=find("textbox", "message"),
                                  value="Hello! Do you have vegetarian dishes?"),
                        self.call("left_click", ref=find("button", "send message"))]
            return [self.call("left_click", ref=find("link", "contact"))]
        if "closed" in task:
            if find("link", "opening hours") and not any("Opening hours" in result for result in results[:-1]):
                return [self.call("left_click", ref=find("link", "opening hours"))]
            return [self.call("get_page_text")]
        return "I don't know how to do that."


def _final(result: str) -> bool:
    """A click that sent a form: the booking, the message, or the payment."""
    return result.startswith(("Clicked Book table", "Clicked Send message", "Clicked Buy gift card"))
