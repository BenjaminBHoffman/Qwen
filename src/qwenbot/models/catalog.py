"""The model cores and how each engine runs them (decisions 3, 19 and 20 in docs/DESIGN.md).

| Role | Model | Port | Why |
| --- | --- | --- | --- |
| brain | Qwen4-35B-A3B | 47620 | Talks: 3B active per token, so it answers in about a second. |
| orchestrator | Muse Glimmer 1.5 | 47621 | Designs, plans, reviews, writes the code, and works NOCA's screens. |
| coder | (optional) | 47622 | Empty by default: "coder" requests go to Glimmer. Set it to try another model. |

Engines (verified December 2026 against each project's documentation; live checks in docs/HANDOFF.md):
- Splash (Inco AI, Apache 2.0; M3 or newer, macOS 26.4+): ``splash serve --model OWNER/REPO:VARIANT --port N
  --max-memory NG`` with ``--idle-release off`` (the scheduler decides residency), ``--max-context NK``, and
  ``--language-only`` for the brain. It picks and downloads each model's DFlash2 draft itself, and takes
  ``reasoning_effort`` in the request ("none" turns reasoning off). It runs both models 2 to 3.5 times faster than
  llama.cpp on an M4 Max.
- llama.cpp, the fallback: ``-m`` (the first shard of a split GGUF), ``--jinja``, ``-ngl 999``, ``-c``, ``-np``,
  127.0.0.1. Qwen4's n-gram table stays on the SSD and its multi-token prediction drafts ("saver", "speed");
  Glimmer drafts with its own DFlash2 GGUF (``-md ... --spec-type draft-dflash2 --spec-draft-n-max 15``). Optional
  groups a build rejects are dropped (server.py). Reasoning effort goes in ``chat_template_kwargs``.

Files: ``qwenbot models download`` puts each model in the Hugging Face cache (``~/.cache/huggingface/hub``), where
Splash looks for it too, so both engines share one copy.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..home import Home
from ..settings import ModelSettings, Settings

ROLES = ("brain", "orchestrator", "coder")
PORTS = {"brain": 47620, "orchestrator": 47621, "coder": 47622}
TITLES = {"brain": "Brain core", "orchestrator": "Orchestration core", "coder": "Coding core"}
MODEL_NAMES = {"brain": "Qwen4-35B-A3B", "orchestrator": "Muse Glimmer 1.5", "coder": "separate coder"}
SAMPLING: dict[str, dict[str, float]] = {
    "brain": {"temperature": 0.7, "top_p": 0.8, "top_k": 20},
    "orchestrator": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
    "coder": {"temperature": 1.0, "top_p": 0.95},
}
SLOTS = {"brain": 2, "orchestrator": 1, "coder": 1}  # llama.cpp splits -c across slots
LANGUAGE_ONLY = frozenset({"brain"})
_SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def hub_cache() -> Path:
    """Where the Hugging Face libraries keep downloads (HF_HUB_CACHE, else HF_HOME/hub, else the default)."""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]).expanduser() / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def snapshot(repo: str, cache: Path) -> Path | None:
    """The newest downloaded snapshot of ``repo`` in the cache, or ``None``."""
    folder = cache / ("models--" + repo.replace("/", "--")) / "snapshots"
    if not folder.is_dir():
        return None
    found = sorted((path for path in folder.iterdir() if path.is_dir()), key=lambda path: path.stat().st_mtime)
    return found[-1] if found else None


@dataclass(frozen=True)
class Spec:
    role: str
    source: str
    quant: str
    context: int
    effort: str
    estimate_gb: float
    port: int
    cache: Path
    folder_override: Path | None = None
    optional: dict[str, list[str]] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return f"{TITLES[self.role]} ({MODEL_NAMES[self.role] if self.role != 'coder' else self.source})"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def hub_model(self) -> str:
        return f"{self.source}:{self.quant}"

    @property
    def folder(self) -> Path | None:
        return self.folder_override or snapshot(self.source, self.cache)

    def download_patterns(self) -> list[str]:
        """What ``hf download --include`` needs: the quant's files (Glimmer's DFlash2 draft among them) and the
        vision projector, which Glimmer uses for NOCA's screens."""
        patterns = [f"*{self.quant}*"]
        if self.role not in LANGUAGE_ONLY:
            patterns.append("mmproj*")
        return patterns

    def _ggufs(self) -> list[Path]:
        folder = self.folder
        if folder is None or not folder.is_dir():
            return []
        return sorted(path for path in folder.rglob("*.gguf"))

    def weights(self) -> Path | None:
        wanted = self.quant.lower()
        found = [path for path in self._ggufs() if wanted in path.name.lower() and not _is_aux(path.name)]
        if not found:
            return None
        firsts = [path for path in found if (m := _SHARD.search(path.name)) is None or int(m.group(1)) == 1]
        return firsts[0] if firsts else found[0]

    def projector(self) -> Path | None:
        if self.role in LANGUAGE_ONLY:
            return None
        found = [path for path in self._ggufs() if path.name.lower().startswith("mmproj")]
        for preferred in ("int4", "f16", "bf16"):
            for path in found:
                if preferred in path.name.lower():
                    return path
        return found[0] if found else None

    def draft(self) -> Path | None:
        """Glimmer's DFlash2 draft GGUF, for llama.cpp (Splash finds its own)."""
        found = [path for path in self._ggufs() if path.name.lower().startswith("dflash")]
        return found[0] if found else None

    # Commands -------------------------------------------------------------------------------------------------
    def command(self, binary: str, *, without: frozenset[str] = frozenset()) -> list[str]:
        return self.llama_command(binary, without=without)

    def llama_command(self, binary: str, *, without: frozenset[str] = frozenset()) -> list[str]:
        model = self.weights()
        if model is None:
            raise FileNotFoundError(f"{self.title} isn't downloaded yet: no *{self.quant}*.gguf for {self.source}. "
                                    f"Run `qwenbot models download {self.role}`.")
        args = [binary, "-m", str(model), "--jinja", "-ngl", "999", "-c", str(self.context),
                "-np", str(SLOTS[self.role]), "--host", "127.0.0.1", "--port", str(self.port)]
        projector = self.projector()
        if projector is not None:
            args += ["--mmproj", str(projector)]
        groups = dict(self.optional)
        draft = self.draft()
        if draft is not None:
            groups.setdefault("speed", ["-md", str(draft), "--spec-type", "draft-dflash2", "--spec-draft-n-max",
                                        "15"])
        for group, extra in groups.items():
            if group not in without:
                args += extra
        return args

    def splash_command(self, binary: str, *, without: frozenset[str] = frozenset()) -> list[str]:
        args = [binary, "serve", "--model", self.hub_model, "--port", str(self.port),
                "--max-memory", f"{max(4, round(self.estimate_gb))}G"]
        groups = {"idle": ["--idle-release", "off"], "context": ["--max-context", f"{self.context // 1024}K"]}
        if self.role in LANGUAGE_ONLY:
            groups["text"] = ["--language-only"]
        for group, extra in groups.items():
            if group not in without:
                args += extra
        return args

    # Requests -------------------------------------------------------------------------------------------------
    def request_options(self, engine: str) -> dict[str, Any]:
        """What a request to this core gets when it doesn't set these itself, for the engine serving it."""
        effort = self.effort.strip().lower()
        sampling = dict(SAMPLING.get(self.role, {}))
        if engine == "splash":
            options: dict[str, Any] = {key: value for key, value in sampling.items() if key != "top_k"}
            if effort:
                options["reasoning_effort"] = "none" if effort in ("off", "none") else effort
            return options
        options = dict(sampling)
        if effort:
            options["chat_template_kwargs"] = ({"enable_thinking": effort not in ("off", "none")}
                                               if self.role == "coder" else {"reasoning_effort": effort})
        return options

    def template_kwargs(self) -> dict[str, Any]:
        return dict(self.request_options("llama.cpp").get("chat_template_kwargs") or {})

    def sampling(self) -> dict[str, float]:
        return dict(SAMPLING.get(self.role, {}))


def _is_aux(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(("mmproj", "mtp-", "dflash")) or "dflash" in lowered


def specs(settings: Settings, home: Home, *, cache: Path | None = None) -> dict[str, Spec]:
    """The cores that have a model of their own: always the brain and the orchestrator; the coder only when a
    separate coder is set (otherwise "coder" requests go to the orchestrator; see ``role_of``)."""
    built: dict[str, Spec] = {}
    root = cache or hub_cache()
    for role in ROLES:
        if role == "coder" and not settings.models.separate_coder:
            continue
        model: ModelSettings = getattr(settings.models, role)
        optional = {}
        if role == "brain":
            optional = {"saver": ["--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU"],
                        "speed": ["--spec-type", "draft-mtp", "--spec-draft-n-max", "3"]}
        built[role] = Spec(role=role, source=model.source, quant=model.quant, context=model.context,
                           effort=model.effort, estimate_gb=model.estimate_gb, port=PORTS[role], cache=root,
                           optional=optional)
    return built


ALIASES = {
    "brain": "brain", "qwen/brain": "brain", "qwen4": "brain",
    "orchestrator": "orchestrator", "qwen/orchestrator": "orchestrator", "glimmer": "orchestrator",
    "noca/planning": "orchestrator", "noca/general": "orchestrator",
    "coder": "coder", "qwen/coder": "coder",
}


def role_of(model: str, available: Any = ROLES) -> str | None:
    """The core a request's ``model`` names. "coder" means the orchestrator unless a separate coder exists."""
    key = (model or "").strip().lower()
    role = ALIASES.get(key) or next((r for r in ROLES if key.endswith("/" + r)), None)
    if role == "coder" and "coder" not in available:
        return "orchestrator"
    return role
