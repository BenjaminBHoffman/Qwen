"""Settings: ``config/qwen.yaml``, read into dataclasses and checked by code (decision 2 in docs/DESIGN.md).

Why not Pydantic (the old project used it): this build's tests must run anywhere, including sandboxes without
packages, and a stand-in validator was the old project's weakest link. Every check here is plain code, so the tests
are the authority.

Guarantees:
- A missing file means the defaults. Unknown keys are reported (named, with the section) and ignored, so an old file
  never stops Qwen; a value of the wrong kind or out of range is a ``SettingsError`` that names it and the fix.
- ``save`` writes the whole file from a commented template, atomically. Notes the owner added by hand are not kept;
  the template's comments are (said at the top of the file).
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_type_hints

import yaml

from .home import Home
from .util.fsutil import write_atomic
from .voice.address import SOUNDS_LIKE

log = logging.getLogger(__name__)

CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")


SENSITIVITIES = ("low", "normal", "high")
PATIENCES = ("quick", "normal", "patient")


class SettingsError(ValueError):
    """A setting with the wrong kind of value. The message names it and says what's allowed."""


@dataclass
class ModelSettings:
    source: str = ""
    quant: str = ""
    context: int = 32768
    effort: str = ""
    estimate_gb: float = 0.0


def _brain() -> ModelSettings:
    return ModelSettings("unsloth/Qwen4-35B-A3B-GGUF", "UD-Q4_K_M", 32768, "off", 24.0)


def _orchestrator() -> ModelSettings:
    return ModelSettings("meta-models/Muse-Glimmer-1.5-30B-GGUF", "INT4-Q4_K", 65536, "high", 21.0)


def _coder() -> ModelSettings:
    # Empty: the orchestrator's model (Glimmer) writes the code (decision 19). To try a separate coder again, set
    # source and quant (for example prithivMLmods/NVIDIA-Nemotron-Labs-Cascade-3-30B-A3B-GGUF and Q4_K_M).
    return ModelSettings("", "", 65536, "", 26.5)


ENGINES = ("auto", "splash", "llama.cpp")


@dataclass
class Models:
    budget_gb: float = 46.0
    engine: str = "auto"
    brain: ModelSettings = field(default_factory=_brain)
    orchestrator: ModelSettings = field(default_factory=_orchestrator)
    coder: ModelSettings = field(default_factory=_coder)
    gateway_port: int = 47610

    @property
    def separate_coder(self) -> bool:
        return bool(self.coder.source.strip() and self.coder.quant.strip())


@dataclass
class Lifecycle:
    doze_after_minutes: float = 2.0
    sleep_after_minutes: float = 30.0
    work_on_battery: bool = False


@dataclass
class Work:
    max_milestones: int = 12
    coder_turns: int = 60
    review_rounds: int = 3
    command_timeout: int = 300
    deliver_to: str = "~/Qwen Projects"


@dataclass
class Noca:
    tag: str = ""
    workbench_sandbox: str = "qwen-work"
    mac_sandbox: str = "qwen-mac"
    workbench_vm: str = ""
    mac_target: str = ""
    mac_approval: str = "each_time"
    vm_cpus: int = 4
    vm_memory_gb: int = 4
    vm_disk_gb: int = 40
    desktop_port: int = 47650  # where Qwen's tunnel shows the workbench's desktop (noca/desktop.py)


@dataclass
class Voice:
    engine: str = "neural-engine"
    speech_server_port: int = 47640
    stt: str = "auto"
    parakeet_model: str = "mlx-community/parakeet-tdt-0.6b-v3"
    whisper_model: str = "base.en"
    tts: str = "auto"
    kokoro_model: str = "mlx-community/Kokoro-82M-bf16"
    cloning_model: str = "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16"
    speech_rate: float = 1.0
    wake_threshold: float = 0.5
    wake_sounds_like: str = "kwen wake up"
    follow_up_seconds: float = 8.0
    smart_turn: bool = True
    design_model: str = "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit"
    voice_id_threshold: float = 0.55
    needs_name: bool = True
    sensitivity: str = "normal"  # how soft a voice starts a turn: low, normal, or high (stream.SENSITIVITY)
    patience: str = "normal"  # how long a pause ends a turn: quick, normal, or patient (stream.PATIENCE)
    longest_turn_seconds: float = 120.0  # the longest one turn may be
    pronounce: list[str] = field(default_factory=list)  # "Word=Respelling": how the voice should say a name
    name_sounds_like: list[str] = field(default_factory=lambda: list(SOUNDS_LIKE))


@dataclass
class Remote:
    enabled: bool = False
    allowed_logins: list[str] = field(default_factory=list)


@dataclass
class Settings:
    name: str = "Qwen"
    home: str = ""  # the owner's town, for the weather ("Philadelphia, PA"); the brain also remembers it if told
    owner: str = ""  # the owner's first name, for Qwen to call them; empty: the Mac account's
    wake_phrase: str = "Qwen wake up"
    persona: str = "qwen"
    corner: str = "bottom-right"
    port: int = 47600
    searxng_url: str = "http://127.0.0.1:47630"
    models: Models = field(default_factory=Models)
    lifecycle: Lifecycle = field(default_factory=Lifecycle)
    work: Work = field(default_factory=Work)
    noca: Noca = field(default_factory=Noca)
    voice: Voice = field(default_factory=Voice)
    remote: Remote = field(default_factory=Remote)

    def check(self) -> Settings:
        """Range checks the type checks can't express; raises ``SettingsError``."""
        if self.corner not in CORNERS:
            raise SettingsError(f"corner must be one of {', '.join(CORNERS)}, not {self.corner!r}.")
        if not self.name.strip() or len(self.name) > 40:
            raise SettingsError("name must be 1 to 40 characters.")
        if not 1024 <= self.port <= 65535 or not 1024 <= self.models.gateway_port <= 65535:
            raise SettingsError("port and models.gateway_port must be between 1024 and 65535.")
        if not 1024 <= self.noca.desktop_port <= 65535:
            raise SettingsError("noca.desktop_port must be between 1024 and 65535.")
        if not 8 <= self.models.budget_gb <= 512:
            raise SettingsError("models.budget_gb must be between 8 and 512.")
        if self.models.engine not in ENGINES:
            raise SettingsError(f"models.engine must be one of {', '.join(ENGINES)}.")
        if self.voice.engine not in ("neural-engine", "gpu"):
            raise SettingsError("voice.engine must be neural-engine or gpu.")
        if not 0 < self.voice.voice_id_threshold < 1:
            raise SettingsError("voice.voice_id_threshold must be between 0 and 1.")
        if self.noca.mac_approval not in ("each_time", "once_per_project"):
            raise SettingsError("noca.mac_approval must be each_time or once_per_project.")
        if not 0 < self.voice.wake_threshold < 1:
            raise SettingsError("voice.wake_threshold must be between 0 and 1.")
        if self.voice.sensitivity not in SENSITIVITIES:
            raise SettingsError(f"voice.sensitivity must be one of {', '.join(SENSITIVITIES)}.")
        if self.voice.patience not in PATIENCES:
            raise SettingsError(f"voice.patience must be one of {', '.join(PATIENCES)}.")
        if not 10 <= self.voice.longest_turn_seconds <= 300:
            raise SettingsError("voice.longest_turn_seconds must be between 10 and 300.")
        for role in ("brain", "orchestrator", "coder"):
            model: ModelSettings = getattr(self.models, role)
            if role == "coder" and not self.models.separate_coder:
                continue
            if not 2048 <= model.context <= 1_048_576:
                raise SettingsError(f"models.{role}.context must be between 2048 and 1048576.")
        return self


def load(home: Home) -> Settings:
    """The settings in ``home``; defaults when the file doesn't exist yet."""
    path = home.settings_file
    if not path.exists():
        return Settings().check()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise SettingsError(f"{path} isn't valid YAML ({exc}). Fix it, or delete it to start from the defaults.")
    if not isinstance(raw, dict):
        raise SettingsError(f"{path} must hold settings as `key: value` lines.")
    return _build(Settings, raw, "").check()


@dataclasses.dataclass
class Synced:
    """What ``sync`` did to qwen.yaml: written new, settings added (with their defaults), and settings removed."""

    created: bool
    added: list[str]
    removed: list[str]

    @property
    def changed(self) -> bool:
        return self.created or bool(self.added or self.removed)


def sync(home: Home) -> Synced:
    """qwen.yaml up to date with this version's settings: those it lacks are written with their defaults, those
    this version no longer has are dropped, and every value it holds is kept (the old file stays as qwen.yaml.bak).
    A file that isn't valid YAML is left alone (``load`` says what's wrong). Run by the installer and as the core
    starts, so a setting added in an update shows up in the file to be edited."""
    path = home.settings_file
    if not path.exists():
        save(home, Settings().check())
        return Synced(True, [], [])
    text = path.read_text(encoding="utf-8")
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise SettingsError(f"{path} isn't valid YAML ({exc}), so it wasn't brought up to date.") from None
    have, want = _paths(raw, Settings), _paths(None, Settings)
    added, removed = sorted(want - have), sorted(have - want)
    if not added and not removed:
        return Synced(False, [], [])
    settings = load(home)
    write_atomic(path.with_name(path.name + ".bak"), text)
    save(home, settings)
    return Synced(False, added, removed)


def _paths(raw: Any, kind: type, prefix: str = "") -> set[str]:
    """The dotted names in ``raw`` (a parsed file), or every setting of ``kind`` when ``raw`` is None."""
    hints = get_type_hints(kind)
    found: set[str] = set()
    keys = hints if raw is None else (raw if isinstance(raw, dict) else {})
    for key in keys:
        name, wanted = f"{prefix}{key}", hints.get(key)
        value = None if raw is None else raw[key]
        if wanted is not None and dataclasses.is_dataclass(wanted) and (raw is None or isinstance(value, dict)):
            found |= _paths(value, wanted, f"{name}.")
        else:
            found.add(name)
    return found


def save(home: Home, settings: Settings) -> None:
    settings.check()
    write_atomic(home.settings_file, render(settings))


def update(home: Home, changes: dict[str, Any]) -> Settings:
    """Apply dotted changes (``{"corner": "top-left", "noca.mac_approval": "once_per_project"}``), check, save."""
    current = load(home)
    tree = dataclasses.asdict(current)
    for dotted, value in changes.items():
        node = tree
        parts = dotted.split(".")
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                raise SettingsError(f"There's no setting called {dotted}.")
            node = node[part]
        if parts[-1] not in node:
            raise SettingsError(f"There's no setting called {dotted}.")
        node[parts[-1]] = value
    changed = _build(Settings, tree, "").check()
    save(home, changed)
    return changed


def _build(kind: type, raw: dict[str, Any], prefix: str) -> Any:
    hints = get_type_hints(kind)
    values: dict[str, Any] = {}
    for key, value in raw.items():
        name = f"{prefix}{key}"
        if key not in hints:
            log.warning("Ignoring the unknown setting %s in qwen.yaml.", name)
            continue
        wanted = hints[key]
        if dataclasses.is_dataclass(wanted):
            if not isinstance(value, dict):
                raise SettingsError(f"{name} must be a section of settings, not {value!r}.")
            values[key] = _build(wanted, value, f"{name}.")
        else:
            values[key] = _coerce(name, wanted, value)
    return kind(**values)


def _coerce(name: str, wanted: Any, value: Any) -> Any:
    if wanted is bool:
        if isinstance(value, bool):
            return value
        raise SettingsError(f"{name} must be true or false, not {value!r}.")
    if wanted is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise SettingsError(f"{name} must be a whole number, not {value!r}.")
    if wanted is float:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        raise SettingsError(f"{name} must be a number, not {value!r}.")
    if wanted is str:
        if isinstance(value, str | int | float) and not isinstance(value, bool):
            return str(value)
        if value is None:
            return ""
        raise SettingsError(f"{name} must be text, not {value!r}.")
    if getattr(wanted, "__origin__", None) is list:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return list(value)
        raise SettingsError(f"{name} must be a list of text, like [a, b].")
    raise SettingsError(f"{name} has a kind this version can't read.")


def render(s: Settings) -> str:
    """The settings file, from its template, so the comments always explain the current values."""
    def q(text: str) -> str:
        return yaml.safe_dump(text, default_style='"').strip()

    def model(role: str, m: ModelSettings, note: str) -> str:
        return (f"  {role}:                    # {note}\n"
                f"    source: {q(m.source)}\n    quant: {q(m.quant)}\n    context: {m.context}\n"
                f"    effort: {q(m.effort)}\n    estimate_gb: {m.estimate_gb:g}\n")

    logins = "[" + ", ".join(q(item) for item in s.remote.allowed_logins) + "]"
    return (
        "# Qwen's settings. The Mac app and `qwenbot` rewrite this whole file from its template, keeping these\n"
        "# comments but not notes you add yourself.\n"
        f"name: {q(s.name)}                 # what Qwen calls itself\n"
        f"home: {q(s.home)}                     # your town, for the weather (for example \"Philadelphia, PA\")\n"
        f"owner: {q(s.owner)}                    # your first name, for Qwen to call you (empty: your Mac account's)\n"
        f"wake_phrase: {q(s.wake_phrase)}      # changing it retrains the wake model (`qwenbot wakeword train`)\n"
        f"persona: {q(s.persona)}               # a file in ~/qwen-home/personas, without .yaml\n"
        f"corner: {q(s.corner)}         # where the panel sits: top-left, top-right, bottom-left, bottom-right\n"
        f"port: {s.port}                     # the core's API, on 127.0.0.1 only\n"
        f"searxng_url: {q(s.searxng_url)}  # local web search the orchestrator uses for docs\n"
        "models:\n"
        f"  budget_gb: {s.models.budget_gb:g}                # memory the models may use together on this Mac\n"
        f"  engine: {q(s.models.engine)}               # auto (Splash, else llama.cpp), splash, or llama.cpp\n"
        f"  gateway_port: {s.models.gateway_port}           # the one local endpoint every model call goes through\n"
        + model("brain", s.models.brain, "Qwen4-35B-A3B: conversation; effort off for quick replies")
        + model("orchestrator", s.models.orchestrator, "Muse Glimmer 1.5: design, plans, review, and the code")
        + model("coder", s.models.coder, "empty: Glimmer codes; or a separate coder, such as Cascade-3")
        + "lifecycle:\n"
        f"  doze_after_minutes: {s.lifecycle.doze_after_minutes:g}\n"
        f"  sleep_after_minutes: {s.lifecycle.sleep_after_minutes:g}\n"
        f"  work_on_battery: {str(s.lifecycle.work_on_battery).lower()}     # heavy model work waits for power\n"
        "work:\n"
        f"  max_milestones: {s.work.max_milestones}\n  coder_turns: {s.work.coder_turns}"
        "              # tool calls per milestone attempt\n"
        f"  review_rounds: {s.work.review_rounds}\n"
        f"  command_timeout: {s.work.command_timeout}          # seconds a command may run unless it asks for more\n"
        f"  deliver_to: {q(s.work.deliver_to)}   # finished projects are copied here, with your approval\n"
        "noca:\n"
        f"  tag: {q(s.noca.tag)}                     # the NOCA release the installer pinned\n"
        f"  workbench_sandbox: {q(s.noca.workbench_sandbox)}\n  mac_sandbox: {q(s.noca.mac_sandbox)}\n"
        f"  workbench_vm: {q(s.noca.workbench_vm)}            # filled in by setup\n"
        f"  mac_target: {q(s.noca.mac_target)}\n"
        f"  mac_approval: {q(s.noca.mac_approval)}   # each_time or once_per_project\n"
        f"  desktop_port: {s.noca.desktop_port}         # this Mac's port for watching the workbench's desktop\n"
        f"  vm_cpus: {s.noca.vm_cpus}\n  vm_memory_gb: {s.noca.vm_memory_gb}\n  vm_disk_gb: {s.noca.vm_disk_gb}\n"
        "voice:\n"
        f"  engine: {q(s.voice.engine)}      # neural-engine (speech-swift's server) or gpu (in-process)\n"
        f"  speech_server_port: {s.voice.speech_server_port}\n"
        f"  stt: {q(s.voice.stt)}                  # auto (Parakeet, else Whisper), parakeet, or whisper\n"
        f"  parakeet_model: {q(s.voice.parakeet_model)}\n  whisper_model: {q(s.voice.whisper_model)}\n"
        f"  tts: {q(s.voice.tts)}\n  kokoro_model: {q(s.voice.kokoro_model)}\n"
        f"  cloning_model: {q(s.voice.cloning_model)}   # \"\" turns voice cloning off\n"
        f"  speech_rate: {s.voice.speech_rate:g}\n  wake_threshold: {s.voice.wake_threshold:g}\n"
        f"  wake_sounds_like: {q(s.voice.wake_sounds_like)}   # how macOS's voices are asked to say the phrase "
        "when training (some spell \"Qwen\" out)\n"
        f"  follow_up_seconds: {s.voice.follow_up_seconds:g}\n"
        f"  smart_turn: {str(s.voice.smart_turn).lower()}          # Smart Turn decides when you've finished\n"
        f"  design_model: {q(s.voice.design_model)}\n"
        f"  voice_id_threshold: {s.voice.voice_id_threshold:g}   # how close a voice must be to your voiceprint\n"
        f"  sensitivity: {q(s.voice.sensitivity)}     # how soft a voice Qwen hears: low, normal, or high\n"
        f"  patience: {q(s.voice.patience)}        # how long a pause before Qwen answers: quick, normal, or patient\n"
        f"  longest_turn_seconds: {s.voice.longest_turn_seconds:g}   # the longest you can speak in one turn (10 to "
        "300)\n"
        f"  needs_name: {str(s.voice.needs_name).lower()}          # answer only to \"Qwen, ...\", in a conversation, "
        "or with its own updates\n"
        f"  name_sounds_like: [{', '.join(q(name) for name in s.voice.name_sounds_like)}]"
        "   # how speech recognition spells the name\n"
        f"  pronounce: [{', '.join(q(entry) for entry in s.voice.pronounce)}]"
        "   # names said your way: \"Word=Respelling\", or exactly, \"Word=/phonemes/\"\n"
        "remote:\n"
        f"  enabled: {str(s.remote.enabled).lower()}             # phones and PCs over Tailscale Serve\n"
        f"  allowed_logins: {logins}\n"
    )


def path_of(text: str) -> Path:
    return Path(text).expanduser()
