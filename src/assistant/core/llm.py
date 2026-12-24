"""Every model call goes through here (NFR-8.2): provider routing, fallback lists, strict JSON, and usage.

Why: the brain, fit scoring, form mapping, claim checks, inbox reading, research, and tailoring all call models, on
four or five different providers. Doing the routing, the fallback rules, the schema handling, and the telemetry once
means every step behaves the same way when a model is down, out of credit, or returns nonsense.

Guarantees:
- A model setting is one model string or a list, tried in order (NFR-7.1). A model that raises, or returns nothing
  usable, hands over to the next with a warning naming both. When no model gives a usable result, the last error
  raised is raised again, so an exhausted credit still stops a run (NFR-5.3); if none raised, the result is empty
  (``""`` or ``None``) and the caller fails safe: it asks, reverts, or waits (NFR-3.3).
- Structured calls send a strict JSON Schema (``strict()``), parse the reply, and hand it to the caller's ``parse``
  (in practice a Pydantic model's ``model_validate``). A reply that doesn't validate counts as nothing usable, so
  the next model gets its turn; nothing half-valid is ever returned.
- Providers that enforce a schema by grammar without showing it to the model (llama-server) also get the schema in
  the system prompt, because otherwise the model never sees the field descriptions.
- Decision models (``kev/``) never generate text; they're skipped here and used through ``decisions.py``.
- Every call is timed by telemetry with the usage its backend reports.
- Errors that aren't ``LLMError`` (programming errors) are never swallowed by the fallback.
- ``stream`` (the conversation, Q-CONV1) yields a reply as it's written, with tool calls, from the first model whose
  backend can stream; a model hands over only before it has yielded anything, since words already said can't be
  taken back. Closing the stream closes the model's connection, which stops its generation.

Security assumptions: this module moves text to and from models and never acts on what comes back. Callers scrub
secrets, mark untrusted text as data, and validate results against fixed registries.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol, TypeVar

from . import net
from .lifecycle import ResourceError
from .modelref import ModelRef, ModelSetting, candidates
from .telemetry import Call, Telemetry, Usage

log = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_TIMEOUT = 900.0
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
LOCAL_URL_ENV = "LOCAL_LLM_URL"
DEFAULT_LOCAL_URL = "http://127.0.0.1:8080/v1"


class LLMError(Exception):
    """A model call failed. The message is plain and says what to do."""


class ModelUnavailable(LLMError):
    """The model couldn't be reached, or didn't answer in time."""


class ModelAuthError(LLMError):
    """The provider rejected the credentials, or they're missing."""


class PlanLimitReached(LLMError):
    """Out of credit, or a plan or spend limit was hit: stop the run at once and tell the owner (NFR-5.3)."""


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class Request:
    system: str
    messages: tuple[Message, ...]
    json_schema: dict[str, Any] | None = None
    schema_name: str = "output"
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    web_search: bool = False
    timeout: float = DEFAULT_TIMEOUT


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage | None = None


@dataclass(frozen=True)
class Tool:
    """A tool the model may call in a conversation: a name, what it does, and its arguments' JSON Schema."""

    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """One call the model made: ``arguments`` is the JSON text it wrote, parsed by whoever runs the tool."""

    id: str
    name: str
    arguments: str = ""

    def parsed(self) -> dict[str, Any]:
        """The arguments as an object; ``{}`` when they aren't one."""
        return parse_json_object(self.arguments) or {}


@dataclass(frozen=True)
class Turn:
    """A message in a conversation with tools: the owner's, the model's (with any calls), or a tool's result."""

    role: Literal["user", "assistant", "tool"]
    content: str = ""
    calls: tuple[ToolCall, ...] = ()
    call_id: str = ""


@dataclass(frozen=True)
class ChatRequest:
    system: str
    turns: tuple[Turn, ...]
    tools: tuple[Tool, ...] = ()
    max_output_tokens: int = 400
    timeout: float = 60.0


@dataclass(frozen=True)
class Delta:
    """A piece of a streamed reply: ``text`` as it's written; the last piece has the step's ``calls`` (complete),
    why it stopped (``finish``: stop, tool_calls, or length), and the usage."""

    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    finish: str = ""
    usage: Usage | None = None


class Backend(Protocol):
    """One provider. ``sees_schema`` says whether the model itself is shown a structured step's schema."""

    sees_schema: bool

    def complete(self, ref: ModelRef, request: Request) -> Completion: ...


class LLM:
    def __init__(self, backends: Mapping[str, Backend], *, telemetry: Telemetry | None = None) -> None:
        self._backends = dict(backends)
        self._telemetry = telemetry

    def backend(self, name: str) -> Backend | None:
        """The backend for a provider (the voice server hooks the local model's to the lifecycle)."""
        return self._backends.get(name)

    def text(
        self,
        models: ModelSetting,
        *,
        system: str,
        prompt: str,
        step: str,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        web_search: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> str:
        """Plain text from the first model that gives any; ``""`` when none did and none raised."""
        return self.chat(
            models,
            system=system,
            messages=[Message("user", prompt)],
            step=step,
            max_output_tokens=max_output_tokens,
            web_search=web_search,
            timeout=timeout,
        )

    def chat(
        self,
        models: ModelSetting,
        *,
        system: str,
        messages: Sequence[Message],
        step: str,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        web_search: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> str:
        """Like ``text``, for a conversation of user and assistant turns."""
        request = Request(system, tuple(messages), None, "output", max_output_tokens, web_search, timeout)
        return self._run(models, request, step, lambda text: text.strip() or None) or ""

    def structured(
        self,
        models: ModelSetting,
        *,
        system: str,
        prompt: str | Sequence[Message],
        schema: Mapping[str, Any],
        parse: Callable[[dict[str, Any]], T],
        step: str,
        schema_name: str = "output",
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        web_search: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> T | None:
        """A validated object from the first model whose reply parses and validates; ``None`` when none did.

        ``schema`` is a JSON Schema (for a Pydantic model, ``Model.model_json_schema()``); it is made strict here.
        ``parse`` turns the decoded JSON into the result and raises ``ValueError`` or ``TypeError`` when it doesn't
        fit (``Model.model_validate`` does exactly that).
        """
        messages = (Message("user", prompt),) if isinstance(prompt, str) else tuple(prompt)
        request = Request(system, messages, strict(schema), schema_name, max_output_tokens, web_search, timeout)

        def accept(text: str) -> T | None:
            data = parse_json_object(text)
            if data is None:
                return None
            try:
                return parse(data)
            except (ValueError, TypeError) as exc:
                log.warning("The %s step got a reply that didn't fit its schema (%s).", step, type(exc).__name__)
                return None

        return self._run(models, request, step, accept)

    def stream(self, models: ModelSetting, *, system: str, turns: Sequence[Turn], tools: Sequence[Tool] = (),
               step: str, max_output_tokens: int = 400, timeout: float = 60.0) -> Iterator[Delta]:
        """A reply as it's written, from the first model in ``models`` whose backend streams (see the module).

        Raises ``LLMError`` when none could start; an error after the first piece ends the stream with it.
        """
        request = ChatRequest(system, tuple(turns), tuple(tools), max_output_tokens, timeout)
        refs = [ModelRef.parse(model) for model in candidates(models) if not ModelRef.parse(model).is_decision_model]
        last_error: LLMError = LLMError(f"No model for the {step} step can stream a conversation.")
        for index, ref in enumerate(refs):
            following = str(refs[index + 1]) if index + 1 < len(refs) else None
            backend = self._backends.get(ref.provider)
            if backend is None or not callable(getattr(backend, "stream", None)):
                _hand_over(step, ref, "it can't stream a conversation", following)
                continue
            with self._timed(step, str(ref)) as call:
                pieces = backend.stream(ref, request)
                try:
                    first = next(pieces, None)
                except LLMError as exc:
                    pieces.close()
                    last_error = exc
                    _hand_over(step, ref, str(exc), following)
                    continue
                try:
                    for piece in itertools.chain([first] if first is not None else [], pieces):
                        if piece.usage is not None and call is not None:
                            call.usage = piece.usage
                        yield piece
                finally:
                    pieces.close()
            return
        raise last_error

    def _run(self, models: ModelSetting, request: Request, step: str, accept: Callable[[str], T | None]) -> T | None:
        refs = [ModelRef.parse(model) for model in candidates(models)]
        language = [ref for ref in refs if not ref.is_decision_model]
        if not language:
            raise LLMError(
                f"The {step} step lists only decision models ({', '.join(map(str, refs))}); "
                "add a language model such as 'local/qwen4' after them."
            )
        last_error: LLMError | None = None
        for index, ref in enumerate(language):
            following = str(language[index + 1]) if index + 1 < len(language) else None
            backend = self._backends.get(ref.provider)
            if backend is None:
                last_error = LLMError(f"No {ref.provider} provider is set up, so '{ref}' can't be used.")
                _hand_over(step, ref, str(last_error), following)
                continue
            prepared = request if backend.sees_schema or request.json_schema is None else _schema_in_prompt(request)
            try:
                with self._timed(step, str(ref)) as call:
                    completion = backend.complete(ref, prepared)
                    if call is not None:
                        call.usage = completion.usage
            except LLMError as exc:
                last_error = exc
                _hand_over(step, ref, str(exc), following)
                continue
            result = accept(completion.text)
            if result is not None:
                return result
            _hand_over(step, ref, "it returned nothing usable", following)
        if last_error is not None:
            raise last_error
        return None

    def _timed(self, step: str, model: str) -> AbstractContextManager[Call | None]:
        return self._telemetry.timed(step, model) if self._telemetry is not None else nullcontext(None)


_ANNOTATIONS = frozenset({"title", "default", "examples"})
_SUBSCHEMA_KEYS = frozenset({"items", "anyOf", "oneOf", "allOf", "prefixItems", "not"})


def strict(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Make a JSON Schema acceptable to OpenAI's strict mode, and portable to grammar-based local servers.

    It inlines local ``$ref``s (and single-entry ``allOf`` wrappers), drops the ``title``, ``default``, and
    ``examples`` annotations (never properties that happen to be named "title"), and gives every object
    ``required`` listing all its properties and ``additionalProperties: false``. Schemas strict mode can't express
    faithfully raise ``ValueError`` instead of being silently changed: a top level that isn't an object, recursion,
    and objects with free-form keys (use a list of ``{name, value}`` items instead, as the brain's ``Intent`` does).
    """
    definitions = {**schema.get("definitions", {}), **schema.get("$defs", {})}
    result = _strict_node(schema, definitions, ())
    if not isinstance(result, dict) or result.get("type") != "object":
        raise ValueError("A structured step's schema must be an object at the top level.")
    return result


def _strict_node(node: Any, definitions: Mapping[str, Any], seen: tuple[str, ...]) -> Any:
    if isinstance(node, list):
        return [_strict_node(item, definitions, seen) for item in node]
    if not isinstance(node, Mapping):
        return node
    if "$ref" in node:
        name = _ref_name(str(node["$ref"]))
        if name in seen:
            raise ValueError(f"The schema refers to '{name}' inside itself; strict() can't inline a recursive schema.")
        if name not in definitions:
            raise ValueError(f"The schema refers to '{name}', which it doesn't define.")
        merged = {**definitions[name], **{key: value for key, value in node.items() if key != "$ref"}}
        return _strict_node(merged, definitions, (*seen, name))
    if isinstance(node.get("allOf"), list) and len(node["allOf"]) == 1:
        merged = {**node["allOf"][0], **{key: value for key, value in node.items() if key != "allOf"}}
        return _strict_node(merged, definitions, seen)
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _ANNOTATIONS or key in ("$defs", "definitions"):
            continue
        if key == "properties":
            out[key] = {name: _strict_node(sub, definitions, seen) for name, sub in value.items()}
        elif key in _SUBSCHEMA_KEYS:
            out[key] = _strict_node(value, definitions, seen)
        else:
            out[key] = value
    if out.get("type") == "object" or "properties" in out:
        extra = out.get("additionalProperties", False)
        if extra is not False and "properties" not in out:
            raise ValueError(
                "Strict mode can't express an object with free-form keys; use a list of {name, value} items."
            )
        out.setdefault("properties", {})
        out["required"] = list(out["properties"])
        out["additionalProperties"] = False
    return out


def _ref_name(ref: str) -> str:
    for prefix in ("#/$defs/", "#/definitions/"):
        if ref.startswith(prefix) and len(ref) > len(prefix):
            return ref[len(prefix) :]
    raise ValueError(f"Only references to the schema's own definitions are supported; found '{ref}'.")


_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(.*?)\n```\s*$", re.DOTALL)


def parse_json_object(text: str) -> dict[str, Any] | None:
    """The JSON object in a model's reply, tolerating a code fence or stray words around it; ``None`` otherwise."""
    clean = text.strip()
    fenced = _FENCE.match(clean)
    if fenced:
        clean = fenced.group(1).strip()
    start, end = clean.find("{"), clean.rfind("}")
    for candidate in (clean, clean[start : end + 1] if 0 <= start < end else ""):
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        return value if isinstance(value, dict) else None
    return None


def http_error_message(response: net.HttpResponse) -> str:
    """The provider's own error message, or the start of the body when it sent no JSON error."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str):
            return error
        if data.get("message"):
            return str(data["message"])
    return response.body.decode("utf-8", errors="replace").strip()[:300] or "(no details)"


def _schema_in_prompt(request: Request) -> Request:
    schema = json.dumps(request.json_schema, separators=(",", ":"), ensure_ascii=False)
    instruction = f"Answer with one JSON object that matches this schema:\n{schema}"
    return replace(request, system=f"{request.system}\n\n{instruction}")


def _hand_over(step: str, ref: ModelRef, reason: str, following: str | None) -> None:
    then = f"trying '{following}' next" if following else "no models are left to try"
    log.warning("The %s step: '%s' didn't work (%s); %s.", step, ref, reason, then)


class LocalBackend:
    """An OpenAI-compatible chat-completions server on the Mac, such as llama-server (spec §6.2).

    The schema goes in ``response_format`` (llama-server turns it into a grammar), and, because the grammar doesn't
    show the model the field descriptions, ``sees_schema`` is false so the schema is also put in the prompt.
    """

    sees_schema = False

    def __init__(
        self,
        base_url: str | None = None,
        *,
        env_var: str = LOCAL_URL_ENV,
        default_url: str = DEFAULT_LOCAL_URL,
        label: str = "local model server",
    ) -> None:
        self._base_url = base_url
        self._env_var = env_var
        self._default_url = default_url
        self._label = label
        self.ensure: Callable[[], AbstractContextManager[Any]] | None = None
        self.extra: dict[str, Any] = {}

    @property
    def base_url(self) -> str:
        return (self._base_url or os.environ.get(self._env_var) or self._default_url).rstrip("/")

    def complete(self, ref: ModelRef, request: Request) -> Completion:
        """One call, with the model held for it when the lifecycle runs the server (``ensure``; decision 131)."""
        try:
            with self.ensure() if self.ensure is not None else nullcontext():
                return self._complete(ref, request)
        except ResourceError as exc:
            raise ModelUnavailable(f"The {self._label} isn't available: {exc}") from None

    def stream(self, ref: ModelRef, request: ChatRequest) -> Iterator[Delta]:
        """A conversation turn as llama-server writes it (server-sent events), with the model held throughout.

        Interface (llama.cpp's server, with ``--jinja``): ``tools`` in the OpenAI shape; each event's
        ``choices[0].delta`` has ``content`` pieces and ``tool_calls`` pieces by ``index`` (the ``id`` and name
        first, then the ``arguments`` text in parts); the last has ``finish_reason``; ``data: [DONE]`` ends it.
        """
        base = self.base_url
        body: dict[str, Any] = {
            "model": ref.model,
            "messages": [{"role": "system", "content": request.system}, *(_wire(turn) for turn in request.turns)],
            "max_tokens": request.max_output_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            **self.extra,
        }
        if request.tools:
            body["tools"] = [{"type": "function", "function": {"name": tool.name, "description": tool.description,
                                                               "parameters": dict(tool.parameters)}}
                             for tool in request.tools]
        try:
            with self.ensure() if self.ensure is not None else nullcontext():
                yield from self._events(base, body, request.timeout)
        except ResourceError as exc:
            raise ModelUnavailable(f"The {self._label} isn't available: {exc}") from None

    def _events(self, base: str, body: dict[str, Any], timeout: float) -> Iterator[Delta]:
        lines = net.stream_lines("POST", f"{base}/chat/completions", timeout=timeout,
                                 body=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
        calls: dict[int, dict[str, str]] = {}
        finish, usage = "", None
        try:
            for line in lines:
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                usage = _usage(chunk.get("usage")) or usage
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    for piece in delta.get("tool_calls") or []:
                        call = calls.setdefault(int(piece.get("index") or 0), {"id": "", "name": "", "arguments": ""})
                        function = piece.get("function") or {}
                        call["id"] = piece.get("id") or call["id"]
                        call["name"] += function.get("name") or ""
                        call["arguments"] += function.get("arguments") or ""
                    if isinstance(delta.get("content"), str) and delta["content"]:
                        yield Delta(text=delta["content"])
                    finish = choice.get("finish_reason") or finish
        except net.StreamRefused as exc:
            if exc.status == 503:
                raise ModelUnavailable(f"The {self._label} at {base} is still loading its model.") from None
            raise LLMError(f"The {self._label} at {base} returned {exc.status}.") from None
        except net.NetError as exc:
            raise ModelUnavailable(f"The {self._label} at {base} isn't answering ({exc}).") from exc
        finally:
            lines.close()
        made = tuple(ToolCall(call["id"] or f"call_{index}", call["name"], call["arguments"])
                     for index, call in sorted(calls.items()) if call["name"])
        yield Delta(calls=made, finish=finish or ("tool_calls" if made else "stop"), usage=usage)

    def _complete(self, ref: ModelRef, request: Request) -> Completion:
        base = self.base_url
        if request.web_search:
            log.warning("'%s' can't search the web; the %s answers from the prompt alone.", ref, self._label)
        body: dict[str, Any] = {
            "model": ref.model,
            "messages": [
                {"role": "system", "content": request.system},
                *({"role": message.role, "content": message.content} for message in request.messages),
            ],
            "max_tokens": request.max_output_tokens,
            **self.extra,
        }
        if request.json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": request.schema_name, "schema": request.json_schema, "strict": True},
            }
        try:
            response = net.post_json(f"{base}/chat/completions", body, timeout=request.timeout)
        except net.NetError as exc:
            raise ModelUnavailable(
                f"The {self._label} at {base} isn't answering ({exc}). Is it running? `assistant doctor` checks it."
            ) from exc
        if response.status == 503:
            raise ModelUnavailable(f"The {self._label} at {base} is still loading its model; try again in a minute.")
        if response.status != 200:
            raise LLMError(f"The {self._label} at {base} returned {response.status}: {http_error_message(response)}")
        try:
            data = response.json()
            message = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"The {self._label} at {base} sent a reply in a shape this assistant can't read.") from exc
        content = message.get("content") if isinstance(message, dict) else None
        usage = _usage(data.get("usage") if isinstance(data, dict) else None)
        return Completion(content if isinstance(content, str) else "", usage)


def _usage(raw: Any) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    details = raw.get("prompt_tokens_details") or {}
    return Usage(int(raw.get("prompt_tokens") or 0), int(raw.get("completion_tokens") or 0),
                 int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0)


def _wire(turn: Turn) -> dict[str, Any]:
    """A turn as an OpenAI-compatible chat message."""
    if turn.role == "tool":
        return {"role": "tool", "tool_call_id": turn.call_id, "content": turn.content}
    message: dict[str, Any] = {"role": turn.role, "content": turn.content}
    if turn.calls:
        message["tool_calls"] = [{"id": call.id, "type": "function",
                                  "function": {"name": call.name, "arguments": call.arguments or "{}"}}
                                 for call in turn.calls]
    return message
