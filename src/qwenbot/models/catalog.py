"""The three model cores, as llama-server runs them (decisions 3 to 5 in docs/DESIGN.md).

| Role | Model | Port | Why |
| --- | --- | --- | --- |
| brain | Qwen4-35B-A3B | 47620 | Talks: 3B active per token, so it answers in about a second. |
| orchestrator | Muse Glimmer 1.5 | 47621 | Designs, plans, reviews: the strongest agent of the three; dense. |
| coder | Nemotron-Labs Cascade-3 | 47622 | Writes the code: 3B active, trained on agentic coding, fast. |

Flags (verified December 2026 against llama.cpp's documentation and model cards; live checks in docs/HANDOFF.md):
- Every role: ``-m`` (the first shard of a split GGUF), ``--jinja`` (the GGUF's own chat template, which tool calls and
  reasoning need), ``-ngl 999`` (all layers on the GPU), ``-c``, ``-np``, and 127.0.0.1 only.
- Qwen4 keeps its 20B n-gram table on the SSD with ``--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU``
  ("saver"), and uses its built-in multi-token prediction with ``--spec-type draft-mtp --spec-draft-n-max 3``
  ("speed"). Both are optional groups: a build that rejects one is started again without it (server.py).
- Vision: a role with a projector file (``mmproj*.gguf``) next to its weights gets ``--mmproj``, which NOCA's
  screenshot tasks need from the brain.

Reasoning effort goes per request in ``chat_template_kwargs``: Qwen4 and Glimmer read ``reasoning_effort``; Cascade-3
reads ``enable_thinking``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..home import Home
from ..settings import ModelSettings, Settings

ROLES = ("brain", "orchestrator", "coder")
PORTS = {"brain": 47620, "orchestrator": 47621, "coder": 47622}
TITLES = {"brain": "Brain core", "orchestrator": "Orchestration core", "coder": "Coding core"}
MODEL_NAMES = {"brain": "Qwen4-35B-A3B", "orchestrator": "Muse Glimmer 1.5", "coder": "Nemotron-Labs Cascade-3 30B-A3B"}
SAMPLING: dict[str, dict[str, float]] = {
    "brain": {"temperature": 0.7, "top_p": 0.8, "top_k": 20},
    "orchestrator": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
    "coder": {"temperature": 1.0, "top_p": 0.95},
}
SLOTS = {"brain": 2, "orchestrator": 1, "coder": 1}
OPTIONAL = {
    "brain": {"saver": ["--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU"],
              "speed": ["--spec-type", "draft-mtp", "--spec-draft-n-max", "3"]},
}
_SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


@dataclass(frozen=True)
class Spec:
    role: str
    source: str
    quant: str
    context: int
    effort: str
    estimate_gb: float
    port: int
    folder: Path
    optional: dict[str, list[str]] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return f"{TITLES[self.role]} ({MODEL_NAMES[self.role]})"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def download_patterns(self) -> list[str]:
        """What ``hf download --include`` needs: the chosen quant's files, and the vision projector."""
        return [f"*{self.quant}*", "mmproj*"]

    def weights(self) -> Path | None:
        """The GGUF to pass to ``-m``: the quant's file, or the first shard of a split one; never a projector."""
        if not self.folder.is_dir():
            return None
        wanted = self.quant.lower()
        found = sorted(path for path in self.folder.rglob("*.gguf")
                       if wanted in path.name.lower() and not _is_aux(path.name))
        if not found:
            return None
        firsts = [path for path in found if (m := _SHARD.search(path.name)) is None or int(m.group(1)) == 1]
        return firsts[0] if firsts else found[0]

    def projector(self) -> Path | None:
        if not self.folder.is_dir():
            return None
        found = sorted(self.folder.rglob("mmproj*.gguf"))
        for preferred in ("f16", "bf16"):
            for path in found:
                if preferred in path.name.lower():
                    return path
        return found[0] if found else None

    def command(self, binary: str, *, without: frozenset[str] = frozenset()) -> list[str]:
        model = self.weights()
        if model is None:
            raise FileNotFoundError(f"{self.title} isn't downloaded yet: no *{self.quant}*.gguf in {self.folder}. "
                                    f"Run `qwenbot models download {self.role}`.")
        args = [binary, "-m", str(model), "--jinja", "-ngl", "999", "-c", str(self.context),
                "-np", str(SLOTS[self.role]), "--host", "127.0.0.1", "--port", str(self.port)]
        projector = self.projector()
        if projector is not None:
            args += ["--mmproj", str(projector)]
        for group, extra in self.optional.items():
            if group not in without:
                args += extra
        return args

    def template_kwargs(self) -> dict[str, Any]:
        effort = self.effort.strip().lower()
        if not effort:
            return {}
        if self.role == "coder":
            return {"enable_thinking": effort not in ("off", "none", "false")}
        return {"reasoning_effort": effort}

    def sampling(self) -> dict[str, float]:
        return dict(SAMPLING[self.role])


def _is_aux(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(("mmproj", "mtp-")) or "dflash" in lowered


def specs(settings: Settings, home: Home) -> dict[str, Spec]:
    built: dict[str, Spec] = {}
    for role in ROLES:
        model: ModelSettings = getattr(settings.models, role)
        built[role] = Spec(role=role, source=model.source, quant=model.quant, context=model.context,
                           effort=model.effort, estimate_gb=model.estimate_gb, port=PORTS[role],
                           folder=home.model_dir(role), optional=dict(OPTIONAL.get(role, {})))
    return built


ALIASES = {
    "brain": "brain", "qwen/brain": "brain", "qwen4": "brain", "noca/general": "brain",
    "orchestrator": "orchestrator", "qwen/orchestrator": "orchestrator", "glimmer": "orchestrator",
    "noca/planning": "orchestrator",
    "coder": "coder", "qwen/coder": "coder", "cascade": "coder",
}


def role_of(model: str) -> str | None:
    """The role a request's ``model`` names; ``None`` for anything else (the gateway refuses it)."""
    key = (model or "").strip().lower()
    if key in ALIASES:
        return ALIASES[key]
    return next((role for role in ROLES if key.endswith("/" + role)), None)
