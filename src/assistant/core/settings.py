"""Settings and the home folder (NFR-8.3, NFR-2.3; spec §7.2 and §7.3).

Why: every part of the assistant reads its settings from ``config/assistant.yaml`` in the home folder
(``~/assistant-home`` unless ``--home`` or ``ASSISTANT_HOME`` says otherwise). A typo there must produce a plain
message that names the file and the setting, not a traceback, so every command can print it and exit with code 2.

Guarantees:
- ``CoreSettings`` holds the spec's defaults; every section rejects unknown keys, so ``voice.prot`` is reported
  rather than silently ignored. Model strings are checked against the grammar, and the brief's time against HH:MM.
- ``load_settings`` raises ``ConfigError`` for a missing file, invalid YAML, or an invalid setting, naming the file
  and the setting and saying how to fix it. Settings an update retired (``retired.py``) are dropped first, so an
  owner's file from before the update keeps working; ``retired_settings`` names them for ``init`` and the doctor.
- ``load_dotenv`` reads ``.env`` without overriding variables already set, tightens it to chmod 600 if it was readable
  by others, and never logs a value.
- ``init_home`` creates the home folder and its starter files, never overwriting one that exists.

Security assumptions: ``.env`` holds the only paid credential and stays in the home folder at chmod 600.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import MutableMapping
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import retired
from .announce import QuietHours
from .fsutil import PRIVATE, write_atomic
from .modelref import ModelStringError, candidates

log = logging.getLogger(__name__)

DEFAULT_HOME = Path.home() / "assistant-home"
HOME_ENV = "ASSISTANT_HOME"
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


class ConfigError(Exception):
    """A configuration problem. The message names the file and the setting, and says how to fix it."""


class Home:
    """The paths of the home folder (spec §7.2)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser()
        self.config = self.root / "config"
        self.data = self.root / "data"
        self.env = self.root / ".env"
        self.assistant_yaml = self.config / "assistant.yaml"
        self.memory_md = self.config / "memory.md"
        self.jobs_config = self.config / "jobs"
        self.research_config = self.config / "research"
        self.memory_db = self.data / "memory.db"
        self.actions = self.data / "actions.jsonl"
        self.telemetry = self.data / "telemetry.db"
        self.devices = self.data / "devices.json"
        self.pairing = self.data / "pairing.json"
        self.goals = self.data / "goals.json"
        self.insights = self.data / "insights.json"
        self.watch = self.data / "watch.json"
        self.voice = self.data / "voice.json"
        self.location = self.data / "location.json"
        self.contacts = self.config / "contacts.yaml"
        self.gate = self.data / "gate.json"
        self.lifecycle = self.data / "lifecycle.jsonl"
        self.tasks_db = self.data / "tasks.db"
        self.gate_rules = self.data / "gate_rules.json"
        self.glimmer_pid = self.data / "glimmer.pid"
        self.llama_pid = self.data / "llama.pid"
        self.autolearn = self.data / "autolearn.json"
        self.brief = self.data / "brief.json"
        self.briefs = self.data / "briefs"
        self.artifacts = self.data / "artifacts"
        self.logs = self.data / "logs"
        self.jobs_data = self.data / "jobs"


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Brain(Section):
    model: str | list[str] = Field(default_factory=lambda: ["local/qwen4", "openai/gpt-6-luna@low"])
    lookup_seconds: float = Field(5, ge=1, le=30)


class Location(Section):
    place: str = ""
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)


class Voice(Section):
    port: int = Field(8765, ge=1024, le=65535)
    speak_replies: bool = True
    tts: Literal["auto", "kokoro", "system"] = "auto"
    kokoro_model: str = "mlx-community/Kokoro-82M-bf16"
    kokoro_voice: str = "af_heart"
    cloning_model: str = "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16"
    speech_rate: float = Field(1.0, gt=0, le=3)
    voice_name: str = ""
    speech_engine: Literal["auto", "parakeet", "whisper"] = "auto"
    parakeet_model: str = "mlx-community/parakeet-tdt-0.6b-v3"
    speech_model: str = "base.en"
    follow_up: bool = True
    follow_up_seconds: float = Field(8, gt=0, le=60)
    barge_in: bool = True
    wake_word: str | bool = "off"
    wake_threshold: float = Field(0.5, gt=0, lt=1)
    confirm_actions: bool = True
    persona: str = "qwen"

    @property
    def wake_phrase(self) -> str | None:
        """The wake phrase, or ``None`` when hands-free listening is off (YAML may read an unquoted off as false)."""
        if self.wake_word is False or str(self.wake_word).strip().lower() in ("off", "", "false", "none"):
            return None
        return str(self.wake_word)


class MemorySection(Section):
    enabled: bool = True


class BriefSection(Section):
    enabled: bool = True
    time: str = "08:30"


class TelemetrySection(Section):
    enabled: bool = False


class Notify(Section):
    desktop: bool = True
    ntfy_topic: str | None = None


class AnnounceSection(Section):
    listen_seconds: float = Field(20, ge=0, le=300)
    quiet_hours: str = "22:00-07:00"
    focus: bool = True


class Remote(Section):
    enabled: bool = False
    hostname: str = ""
    allowed_logins: list[str] = Field(default_factory=list)


class Browser(Section):
    """The browser agent's models, for errands and the job applier (Q-WEB1, Q-WEB2, Q-MOD1): local models, tried in
    order; Claude's browser use tool only when it's named, per run or as a fallback."""

    model: str | list[str] = Field(default_factory=lambda: ["local/qwen4"])
    claude: str = ""
    claude_fallback: bool = False


class Planner(Section):
    model: str | list[str] = Field(default_factory=lambda: ["local/qwen4"])
    glimmer: str = ""
    reasoning: Literal["low", "medium", "high", "xhigh"] = "medium"


class Tasks(Section):
    max_parallel: int = Field(2, ge=1, le=8)


class Triggers(Section):
    enabled: bool = True
    interval_minutes: float = Field(15, ge=1)


class LifecycleSection(Section):
    enabled: bool = True
    doze_after_minutes: float = Field(2, gt=0)
    sleep_after_minutes: float = Field(30, gt=0)
    local_model: Literal["managed", "external"] = "managed"
    on_battery: Literal["wait", "allow"] = "wait"


class LearningSection(Section):
    enabled: bool = False
    url: str = "http://127.0.0.1:8888"
    reflect_every_days: float = Field(7, gt=0)
    automatic: bool = True
    automatic_model: str = "local/qwen4"
    automatic_per_day: int = Field(5, ge=0)


class GateSection(Section):
    ask: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=lambda: ["web.purchase"])
    daily: dict[str, int] = Field(default_factory=lambda: {"email.send": 25, "message.send": 40,
                                                           "calendar.add": 20, "web.submit": 20,
                                                           "image.cloud": 30})
    blocked_hosts: list[str] = Field(default_factory=list)
    approval_minutes: float = Field(15, gt=0)
    confidence: float = Field(0.7, ge=0, le=1)
    message_wait_seconds: float = Field(10, ge=0, le=60)


class CoreSettings(Section):
    name: str = "Qwen"
    user_name: str = ""
    plugins: list[str] = Field(default_factory=lambda: ["jobs", "research", "weather"])
    brain: Brain = Field(default_factory=Brain)
    planner: Planner = Field(default_factory=Planner)
    browser: Browser = Field(default_factory=Browser)
    voice: Voice = Field(default_factory=Voice)
    memory: MemorySection = Field(default_factory=MemorySection)
    brief: BriefSection = Field(default_factory=BriefSection)
    telemetry: TelemetrySection = Field(default_factory=TelemetrySection)
    notify: Notify = Field(default_factory=Notify)
    announce: AnnounceSection = Field(default_factory=AnnounceSection)
    location: Location = Field(default_factory=Location)
    remote: Remote = Field(default_factory=Remote)
    tasks: Tasks = Field(default_factory=Tasks)
    triggers: Triggers = Field(default_factory=Triggers)
    lifecycle: LifecycleSection = Field(default_factory=LifecycleSection)
    learning: LearningSection = Field(default_factory=LearningSection)
    gate: GateSection = Field(default_factory=GateSection)


ASSISTANT_YAML = """\
# Qwen's core settings. Every setting is optional; the values below are the defaults.
# Edit freely: when Qwen changes a value itself, your comments and layout are kept.
name: Qwen
user_name: ""
plugins: [jobs, research, weather] # capabilities, in the order their instant commands are tried
brain:
  model: [local/qwen4, openai/gpt-6-luna@low]   # tried in order: the local model first, OpenAI as the backup
  lookup_seconds: 5                # a lookup mid-conversation; past this it's finished in the background
voice:
  port: 8765
  speak_replies: true
  tts: auto                        # auto (Kokoro when it's installed), kokoro, or system
  kokoro_model: mlx-community/Kokoro-82M-bf16
  kokoro_voice: af_heart           # the voice when the persona doesn't name one
  cloning_model: mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16  # clones a persona's recording; "" turns cloning off
  speech_rate: 1.0
  voice_name: ""                   # a macOS voice for the system fallback, such as "Samantha"
  speech_engine: auto              # auto (Parakeet, else Whisper), parakeet, or whisper
  parakeet_model: mlx-community/parakeet-tdt-0.6b-v3
  speech_model: base.en
  follow_up: true                  # listen again after a spoken question
  follow_up_seconds: 8
  barge_in: true                   # talking over a reply stops it
  wake_word: "off"                 # qwen_wake_up once trained (`assistant wakeword train`), or hey_jarvis
  wake_threshold: 0.5
  confirm_actions: true            # ask "Should I go ahead?" before changing anything
  persona: qwen                    # a file in config/personas: who Qwen sounds and acts like
memory:
  enabled: true
brief:
  enabled: true
  time: "08:30"
telemetry:
  enabled: false                   # "turn on performance tracking" sets this
notify:
  desktop: true
  ntfy_topic: null                 # a private ntfy.sh topic sends notifications to your phone too
location:                          # where the Mac is, for the weather: `assistant location "Portland, OR"`
  place: ""
  latitude: null
  longitude: null
announce:                          # finished tasks, approvals, reminders: said aloud first (Q-NOTE)
  listen_seconds: 20               # after saying one, wait this long for your answer, then post a notification
  quiet_hours: "22:00-07:00"       # nothing said aloud then, only notifications; "" for none
  focus: true                      # the Mac's Focus counts as quiet hours (reading it needs Full Disk Access)
remote:
  enabled: false                   # `assistant remote setup` turns this on
  hostname: ""
  allowed_logins: []
tasks:
  max_parallel: 2
planner:                           # turns requests that take several steps into plans (Q-TASK1, Q-MOD1)
  model: [local/qwen4]             # with Glimmer set up: [glimmer/muse-glimmer-1.5, local/qwen4]
  glimmer: ""                      # Muse Glimmer 1.5's GGUF file, run on demand on port 8081 (docs/SETUP.md)
  reasoning: medium                # Glimmer's reasoning effort: low, medium, high, or xhigh
browser:                           # the browser agent, for errands and the job applier (Q-WEB1, Q-WEB2)
  model: [local/qwen4]             # tried in order; measure others first: assistant browser compare
  claude: ""                       # Claude's browser tool, off; such as claude-opus-5-5 (needs ANTHROPIC_API_KEY)
  claude_fallback: false           # true: when the local models can't finish an errand, Claude tries it
triggers:
  enabled: true
  interval_minutes: 15
lifecycle:                         # asleep, dozing, awake, working: what runs when (Q-LIFE)
  enabled: true                    # false keeps the models loaded all the time, as before
  doze_after_minutes: 2            # this long with no conversation and no task: doze (the local model stops)
  sleep_after_minutes: 30          # this much longer: sleep (speech recognition and the voice unload too)
  local_model: managed             # managed: Qwen starts and stops llama-server; external: a LaunchAgent runs it
  on_battery: wait                 # wait: background work waits for power; allow: it runs on battery too
learning:
  enabled: false                   # the learning server's weekly suggestions, which wait for your approval
  url: http://127.0.0.1:8888
  reflect_every_days: 7
  automatic: true                  # remember lasting facts and preferences from what you say, on its own
  automatic_model: local/qwen4     # local only: conversations never leave the Mac for this
  automatic_per_day: 5
gate:                              # every outbound action asks here first: allow, ask you, or deny
  ask: []                         # kinds to always ask about, such as [web.submit]; else only when unsure
  deny: [web.purchase]             # remove web.purchase to let errands ask before buying instead
  daily: {email.send: 25, message.send: 40, calendar.add: 20, web.submit: 20, image.cloud: 30}
  blocked_hosts: []                # sites errands may never visit, such as [example.com]
  approval_minutes: 15             # how long background work waits for "approve" before giving up
  confidence: 0.7                 # below this score from the model, Qwen asks first
  message_wait_seconds: 10        # a message approved on its own waits this long; "stop" cancels it
"""
ENV_TEMPLATE = """\
# Secrets for the assistant. This file must stay at chmod 600.
# The only paid credential; it is sent only to OpenAI, in the Authorization header, and never logged.
OPENAI_API_KEY=
# Optional overrides:
# OPENAI_BASE_URL=https://api.openai.com/v1
# LOCAL_LLM_URL=http://127.0.0.1:8080/v1
# ASSISTANT_CODEX_BIN=codex
"""


def resolve_home(option: str | Path | None = None, environ: MutableMapping[str, str] = os.environ) -> Home:
    """``--home`` first, then ``ASSISTANT_HOME``, then ``~/assistant-home``."""
    chosen = option or environ.get(HOME_ENV) or DEFAULT_HOME
    return Home(Path(chosen))


def load_settings(home: Home) -> CoreSettings:
    path = home.assistant_yaml
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{path} doesn't exist. Run `assistant init` to create it.") from None
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise ConfigError(f"{path} isn't valid YAML{where}. Fix that line and try again.") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold settings (name: value lines) at the top level.")
    found = retired.strip(data, retired.ASSISTANT_YAML)
    if found:
        log.info("%s", retired.describe(str(path), found))
    try:
        settings = CoreSettings.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(describe(path, exc)) from None
    for name, models in (("brain.model", settings.brain.model), ("browser.model", settings.browser.model)):
        try:
            candidates(models)
        except ModelStringError as exc:
            raise ConfigError(f"{path}: {name}: {exc}") from None
    try:
        QuietHours.parse(settings.announce.quiet_hours)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    if not _TIME.fullmatch(settings.brief.time):
        raise ConfigError(f"{path}: brief.time must be a 24-hour time such as \"08:30\", not {settings.brief.time!r}.")
    for name in settings.plugins:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
            raise ConfigError(f"{path}: plugins: {name!r} isn't a capability name (lower case letters and digits).")
    return settings


def retired_settings(home: Home) -> str:
    """What ``assistant.yaml`` lists that an update retired, as one sentence saying what to do; empty if nothing.

    A file that can't be read or parsed has nothing to report here: ``load_settings`` explains that problem.
    """
    try:
        data = yaml.safe_load(home.assistant_yaml.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return ""
    return retired.describe(str(home.assistant_yaml), retired.strip(data, retired.ASSISTANT_YAML))


def describe(path: Path, exc: ValidationError) -> str:
    """Pydantic's errors as one plain sentence per setting (at most five)."""
    lines = []
    for error in exc.errors()[:5]:
        where = ".".join(str(part) for part in error["loc"]) or "the top level"
        if error["type"] == "extra_forbidden":
            lines.append(f"{where} isn't a setting; check its spelling, or remove it")
        else:
            lines.append(f"{where}: {error['msg']}")
    more = exc.error_count() - len(lines)
    return f"{path}: " + "; ".join(lines) + (f"; and {more} more" if more > 0 else "") + "."


def load_dotenv(home: Home, environ: MutableMapping[str, str] = os.environ) -> dict[str, str]:
    """Read ``.env`` into ``environ`` without overriding what's already set. Returns what the file holds."""
    path = home.env
    if not path.exists():
        return {}
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        os.chmod(path, PRIVATE)
        log.warning("%s could be read by other users; it's now chmod 600.", path)
    values: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if not separator or not _KEY.fullmatch(key):
            raise ConfigError(f"{path}, line {number}, isn't in the form KEY=value.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
        if value and key not in environ:
            environ[key] = value
    return values


def init_home(home: Home) -> list[Path]:
    """Create the home folder and its starter files; returns the files created. Existing files are left alone."""
    for folder in (home.config, home.data, home.logs, home.briefs, home.artifacts, home.jobs_data):
        folder.mkdir(parents=True, exist_ok=True)
    created = []
    if not home.assistant_yaml.exists():
        write_atomic(home.assistant_yaml, ASSISTANT_YAML)
        created.append(home.assistant_yaml)
    if not home.env.exists():
        write_atomic(home.env, ENV_TEMPLATE, mode=PRIVATE)
        created.append(home.env)
    if not home.contacts.exists():
        from .contacts import CONTACTS_YAML

        write_atomic(home.contacts, CONTACTS_YAML, mode=PRIVATE)
        created.append(home.contacts)
    return created
