"""Model strings: ``<provider-prefix><model>[@effort]`` (spec §6.4).

Why a separate module: settings, ``llm.py``, telemetry, and the doctor all need to read model strings, and they
must agree on what one means. Parsing here, once, with plain error messages, also catches typos at load time
rather than at the first paid call.

Guarantees:
- ``ModelRef.parse`` accepts exactly the grammar below and raises ``ModelStringError`` (a ``ValueError``) with a
  fix for anything else.
- An unprefixed string must be a Claude model ID (``claude-...``). Anything else gets a suggestion, so a missing
  ``openai/`` can't silently send a request to the wrong provider.
- Effort levels are checked against the levels OpenAI documents (none, minimal, low, medium, high, xhigh, max),
  only on providers that take one, and against levels a model is known to reject (GPT-6.2 Sol rejects ``none``).

| Prefix | Provider |
| --- | --- |
| ``openai/`` | OpenAI Responses API |
| ``codex/`` | The Codex CLI (ChatGPT plan) |
| ``local/`` | An OpenAI-compatible local server (llama-server, LM Studio, vLLM) |
| ``ollama/`` | Ollama ``/api/chat`` |
| ``magnitude/`` | Magnitude's local API |
| ``kev/`` | Decision models at ``/v1/systemone`` |
| ``claude-code/`` | The Claude Code CLI |
| ``glimmer/`` | Muse Glimmer 1.5 on its own llama-server (port 8081): the planner |
| (none) | The Anthropic API, for a Claude model ID |
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

PREFIXES: dict[str, str] = {
    "openai/": "openai",
    "codex/": "codex",
    "local/": "local",
    "ollama/": "ollama",
    "magnitude/": "magnitude",
    "glimmer/": "glimmer",
    "kev/": "kev",
    "claude-code/": "claude-code",
}
ANTHROPIC = "anthropic"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
TAKES_EFFORT = frozenset({"openai", "codex", ANTHROPIC, "claude-code"})
PAID_PER_TOKEN = frozenset({"openai", ANTHROPIC})
REJECTED_EFFORTS: dict[str, frozenset[str]] = {"gpt-6.2-sol": frozenset({"none"})}

_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]*$")

ModelSetting = str | Sequence[str]


class ModelStringError(ValueError):
    """A model string that doesn't follow the grammar. The message says how to fix it."""


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str
    effort: str | None = None

    @classmethod
    def parse(cls, text: str) -> ModelRef:
        raw = text.strip()
        if not raw:
            raise ModelStringError("A model setting is empty; use a string such as 'local/qwen4'.")
        body, at, effort = raw.partition("@")
        if at and not effort:
            raise ModelStringError(f"'{raw}' ends with '@'; add an effort ({', '.join(EFFORTS)}) or remove the '@'.")
        provider = next((name for prefix, name in PREFIXES.items() if body.startswith(prefix)), None)
        if provider is None:
            if not body.startswith("claude-"):
                raise ModelStringError(
                    f"'{raw}' has no provider prefix. Use one of {', '.join(PREFIXES)} (for example "
                    f"'openai/{body}' or 'local/{body}'), or a Claude model ID such as 'claude-opus-5-5'."
                )
            provider, name = ANTHROPIC, body
        else:
            name = body[len(next(p for p, n in PREFIXES.items() if n == provider)) :]
        if not name or not _MODEL_NAME.match(name):
            raise ModelStringError(f"'{raw}' has no usable model name after its prefix.")
        if effort:
            _check_effort(raw, provider, name, effort)
        return cls(provider, name, effort or None)

    def __str__(self) -> str:
        prefix = next((p for p, n in PREFIXES.items() if n == self.provider), "")
        return f"{prefix}{self.model}" + (f"@{self.effort}" if self.effort else "")

    @property
    def is_decision_model(self) -> bool:
        return self.provider == "kev"


def candidates(setting: ModelSetting) -> list[str]:
    """Every model in a setting, in order, validated, without repeats. A single string is a list of one."""
    items = [setting] if isinstance(setting, str) else list(setting)
    if not items:
        raise ModelStringError("A model list is empty; give at least one model, such as 'local/qwen4'.")
    seen: dict[str, None] = {}
    for item in items:
        if not isinstance(item, str):
            raise ModelStringError(f"Model lists hold strings; found {item!r}.")
        seen.setdefault(str(ModelRef.parse(item)), None)
    return list(seen)


def primary(setting: ModelSetting) -> str:
    """The first model of a setting: the one normally used."""
    return candidates(setting)[0]


def provider(setting: ModelSetting) -> str:
    """The provider of a model string; for a list, the first entry decides."""
    return ModelRef.parse(primary(setting)).provider


def _check_effort(raw: str, provider_name: str, name: str, effort: str) -> None:
    if effort not in EFFORTS:
        raise ModelStringError(f"'{raw}' has an unknown effort '{effort}'; use one of {', '.join(EFFORTS)}.")
    if provider_name not in TAKES_EFFORT:
        raise ModelStringError(f"'{raw}': {provider_name} models don't take an effort level; remove '@{effort}'.")
    if effort in REJECTED_EFFORTS.get(name, frozenset()):
        raise ModelStringError(f"'{raw}': {name} rejects effort '{effort}'; use low, medium, high, xhigh, or max.")
