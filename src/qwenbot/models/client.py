"""Calling a model core through the gateway: whole replies (``chat``) or streamed ones (``stream``), with tool calls in
OpenAI's format, which llama-server's ``--jinja`` templates produce.

Guarantees:
- Background calls (the default) survive preemption: a 503 of type ``qwen_preempted`` or ``qwen_busy`` is retried
  with growing waits until ``retry_for`` seconds pass or ``stop`` is set. Conversation calls are ``urgent`` and
  aren't retried, since a person is waiting.
- Tool-call arguments are parsed as JSON; ones that aren't valid JSON are kept raw with ``error`` set, so the caller
  can tell the model what went wrong rather than crash.
- ``extract_json`` finds the first JSON object or array in a reply (with or without code fences), since a reasoning
  model's final text sometimes wraps it in prose.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..util import net

log = logging.getLogger(__name__)

RETRYABLE = ("qwen_preempted", "qwen_busy")
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


class ModelError(RuntimeError):
    """A model call that produced no usable reply; the message says why in plain words."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw: str = ""
    error: str = ""

    def message(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.raw or
                                                                 json.dumps(self.arguments)}}


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning: str = ""
    finish: str = ""
    usage: dict[str, Any] = field(default_factory=dict)

    def assistant_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [call.message() for call in self.tool_calls]
        return message


class ModelClient:
    def __init__(self, base_url: str, *, timeout: float = 1800.0, retry_for: float = 6 * 3600.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout, self.retry_for, self._sleep = timeout, retry_for, sleep

    def chat(self, role: str, messages: Sequence[dict[str, Any]], *, tools: Sequence[dict[str, Any]] | None = None,
             max_tokens: int | None = None, temperature: float | None = None, urgent: bool = False,
             purpose: str = "", stop: threading.Event | None = None,
             extra: dict[str, Any] | None = None) -> Reply:
        body = self._body(role, messages, tools, max_tokens, temperature, extra, stream=False)
        headers = self._headers(urgent, purpose)
        began, wait = time.monotonic(), 2.0
        while True:
            if stop is not None and stop.is_set():
                raise ModelError("Stopped.")
            try:
                response = net.post_json(f"{self.base_url}/v1/chat/completions", body, timeout=self.timeout,
                                         headers=headers, max_bytes=64 * 1024 * 1024)
            except net.NetError as exc:
                raise ModelError(f"The model gateway didn't answer ({exc}). Is Qwen's core running?") from exc
            if response.status == 200:
                return _reply(response.json())
            kind, message = _error(response)
            if kind in RETRYABLE and not urgent and time.monotonic() - began < self.retry_for:
                log.info("The %s is busy (%s); trying again in %.0f s.", role, kind, wait)
                self._sleep(wait)
                wait = min(wait * 2, 60.0)
                continue
            raise ModelError(message or f"The {role} answered {response.status}.")

    def stream(self, role: str, messages: Sequence[dict[str, Any]], *,
               tools: Sequence[dict[str, Any]] | None = None, max_tokens: int | None = None,
               urgent: bool = True, purpose: str = "", cancel: threading.Event | None = None,
               extra: dict[str, Any] | None = None) -> Iterator[tuple[str, Any]]:
        """Yields ``("text", piece)``, ``("reasoning", piece)``, then ``("reply", Reply)`` with the whole of it."""
        body = self._body(role, messages, tools, max_tokens, None, extra, stream=True)
        lines = net.stream_lines("POST", f"{self.base_url}/v1/chat/completions", timeout=self.timeout,
                                 body=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **self._headers(urgent, purpose)})
        reply, calls = Reply(), _CallBuilder()
        try:
            for line in lines:
                if cancel is not None and cancel.is_set():
                    break
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except ValueError:
                    continue
                if "error" in event:
                    raise ModelError(str((event["error"] or {}).get("message") or "The model stopped."))
                for choice in event.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if piece := delta.get("reasoning_content"):
                        reply.reasoning += piece
                        yield "reasoning", piece
                    if piece := delta.get("content"):
                        reply.content += piece
                        yield "text", piece
                    for part in delta.get("tool_calls") or []:
                        calls.add(part)
                    if choice.get("finish_reason"):
                        reply.finish = choice["finish_reason"]
                if event.get("usage"):
                    reply.usage = event["usage"]
        except net.StreamRefused as exc:
            raise ModelError(_refusal(exc)) from exc
        except net.NetError as exc:
            raise ModelError(f"The {role} stopped answering ({exc}).") from exc
        finally:
            lines.close()
        reply.tool_calls = calls.build()
        yield "reply", reply

    def _body(self, role: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]] | None,
              max_tokens: int | None, temperature: float | None, extra: dict[str, Any] | None, *,
              stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"model": role, "messages": list(messages), "stream": stream}
        if tools:
            body["tools"] = list(tools)
        if max_tokens:
            body["max_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        body.update(extra or {})
        return body

    @staticmethod
    def _headers(urgent: bool, purpose: str) -> dict[str, str]:
        headers = {"X-Qwen-Purpose": purpose[:80]}
        if urgent:
            headers["X-Qwen-Urgent"] = "1"
        return headers


class _CallBuilder:
    def __init__(self) -> None:
        self._parts: dict[int, dict[str, str]] = {}

    def add(self, part: dict[str, Any]) -> None:
        index = int(part.get("index") or 0)
        slot = self._parts.setdefault(index, {"id": "", "name": "", "arguments": ""})
        slot["id"] = part.get("id") or slot["id"]
        function = part.get("function") or {}
        slot["name"] += function.get("name") or ""
        slot["arguments"] += function.get("arguments") or ""

    def build(self) -> list[ToolCall]:
        return [_call(slot["id"] or f"call_{index}", slot["name"], slot["arguments"])
                for index, slot in sorted(self._parts.items()) if slot["name"]]


def _call(call_id: str, name: str, raw: Any) -> ToolCall:
    if isinstance(raw, dict):
        return ToolCall(call_id, name, raw, json.dumps(raw))
    text = str(raw or "").strip() or "{}"
    try:
        value = json.loads(text)
    except ValueError:
        value = extract_json(text)
        if not isinstance(value, dict):
            return ToolCall(call_id, name, {}, text, "The arguments weren't valid JSON.")
    if not isinstance(value, dict):
        return ToolCall(call_id, name, {}, text, "The arguments must be a JSON object.")
    return ToolCall(call_id, name, value, text)


def _reply(data: dict[str, Any]) -> Reply:
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    calls = [_call(item.get("id") or f"call_{n}", (item.get("function") or {}).get("name") or "",
                   (item.get("function") or {}).get("arguments"))
             for n, item in enumerate(message.get("tool_calls") or [])]
    return Reply(content=message.get("content") or "", tool_calls=[c for c in calls if c.name],
                 reasoning=message.get("reasoning_content") or "", finish=choice.get("finish_reason") or "",
                 usage=data.get("usage") or {})


def _error(response: net.HttpResponse) -> tuple[str, str]:
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return "", ""
    return str(error.get("type") or ""), str(error.get("message") or "")


def _refusal(exc: net.StreamRefused) -> str:
    try:
        error = json.loads(exc.body.decode()).get("error") or {}
        return str(error.get("message") or exc)
    except (ValueError, AttributeError):
        return str(exc)


def extract_json(text: str) -> Any | None:
    """The first JSON object or array in ``text``, or ``None``."""
    candidates = [match.group(1) for match in _FENCE.finditer(text or "")] + [text or ""]
    decoder = json.JSONDecoder()
    for candidate in candidates:
        for index, char in enumerate(candidate):
            if char in "{[":
                try:
                    value, _ = decoder.raw_decode(candidate[index:])
                    return value
                except ValueError:
                    continue
    return None
