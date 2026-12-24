"""The interface every capability implements, and the results its actions return (FR-F1, FR-F2, FR-B1).

Why: the assistant is a core that anything can plug into. A capability declares its actions (each with an ID, a
description for the brain, slots, and optional regex "quick patterns" that run it instantly), and may add help, a
state summary for the brain, a brief section, watched events, goal metrics, the models it uses, and doctor checks.

Results an action can return:
- ``Reply`` (or a plain ``str``, or a list of replies): spoken briefly, shown in full (FR-A4).
- ``Confirm``: a change that waits for a spoken yes (FR-B3).
- ``Dialog``: the capability takes over the conversation, handled on the Mac (FR-B4).
- ``Task``: long work for the background queue, with an immediate acknowledgment (FR-B5).

Guarantees:
- Action IDs and quick patterns are validated when an ``Action`` is created: a pattern can't fill a slot the action
  doesn't declare, and a bad regex fails at load time, not at the first request.
- ``load_plugins`` never lets one capability break the others (NFR-7.2): a capability that is missing, fails to
  import, fails to start, or declares duplicate action IDs is skipped with a plain warning.
- The core never imports a capability (NFR-8.1): built-ins are named by ``"module:Class"`` strings and imported only
  when chosen, and others come from the ``assistant.plugins`` entry-point group.

Security assumptions: quick patterns run on the owner's own words; slot values are passed to actions as text, and
each action validates its own slots. ``state()`` must summarize with counts and names, never personal values,
because it goes into the brain's prompt.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol

from .actionlog import ActionLog

if TYPE_CHECKING:
    from .artifacts import Artifacts
    from .decisions import Decisions
    from .learning import Learning
    from .llm import LLM
    from .memory import Memory
    from .telemetry import Telemetry

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "assistant.plugins"
_ACTION_ID = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_PLUGIN_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


@dataclass(frozen=True)
class Reply:
    say: str
    show: str = ""
    follow_up: bool = False


@dataclass(frozen=True)
class Confirm:
    """A change that runs only after a spoken yes. ``question`` names the change, e.g. "Submit 3 applications"."""

    question: str
    run: Callable[[], Result]
    declined: str = "Okay, I won't."


class Dialog(ABC):
    """A conversation a capability takes over. Everything said during it stays on the Mac (FR-B4)."""

    quick_replies: ClassVar[tuple[str, ...]] = ("Skip", "Undo", "Stop")

    @abstractmethod
    def start(self) -> Reply: ...

    @abstractmethod
    def handle(self, text: str) -> Reply: ...

    @property
    @abstractmethod
    def done(self) -> bool: ...


@dataclass(frozen=True)
class Task:
    """Background work. ``name`` is unique among queued and running tasks; ``ack`` is said at once."""

    name: str
    work: Callable[[], Reply | str]
    ack: str


Result = Reply | str | list[Reply] | Confirm | Dialog | Task


@dataclass(frozen=True)
class Action:
    """One thing a capability can do. ``quick`` holds regexes matched against the whole request (FR-B1).

    ``lookup`` marks an action that only reads (texts, the calendar, the weather) and answers within seconds: in a
    conversation, its answer goes back to the brain, which says what it found (Q-CONV2). Any other action acts, and
    its own reply (a question, a confirmation) ends the turn."""

    id: str
    description: str
    run: Callable[[Mapping[str, str]], Result]
    slots: tuple[str, ...] = ()
    quick: tuple[str, ...] = ()
    lookup: bool = False
    _patterns: tuple[re.Pattern[str], ...] = field(init=False, repr=False, compare=False, default=())

    def __post_init__(self) -> None:
        if not _ACTION_ID.match(self.id):
            raise ValueError(f"Action ID {self.id!r} must be lower case letters, digits, and underscores.")
        compiled = []
        for pattern in self.quick:
            try:
                regex = re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"Quick pattern {pattern!r} of action '{self.id}' isn't a valid regex: {exc}") from exc
            unknown = set(regex.groupindex) - set(self.slots)
            if unknown:
                raise ValueError(f"Quick pattern of action '{self.id}' fills undeclared slots: {sorted(unknown)}.")
            compiled.append(regex)
        object.__setattr__(self, "_patterns", tuple(compiled))

    def match(self, text: str) -> dict[str, str] | None:
        """The filled slots when a quick pattern matches the whole request, else ``None``."""
        normalized = normalize(text)
        for regex in self._patterns:
            found = regex.fullmatch(normalized)
            if found:
                return {key: value.strip() for key, value in found.groupdict().items() if value and value.strip()}
        return None


@dataclass(frozen=True)
class Event:
    """Something worth telling the owner.

    ``notify`` events are spoken and sent at once; ``info`` events wait for the brief.
    """

    id: str
    say: str
    show: str = ""
    level: Literal["notify", "info"] = "info"


@dataclass(frozen=True)
class BriefSection:
    title: str
    say: str
    show: str


@dataclass(frozen=True)
class Metric:
    """A count a goal can track, such as interviews; ``count(since)`` says how many happened since a time."""

    name: str
    description: str
    count: Callable[[datetime], int]


@dataclass(frozen=True)
class Check:
    """One doctor result. A failure always says how to fix it."""

    name: str
    ok: bool
    detail: str = ""
    fix: str = ""


@dataclass(frozen=True)
class PluginContext:
    """What a capability receives from the core: its home folder and the shared services.

    ``announce(say, show)`` tells the owner something, in the open window and as a notification.
    """

    home: Path
    log: ActionLog
    llm: LLM | None = None
    memory: Memory | None = None
    telemetry: Telemetry | None = None
    announce: Callable[[str, str], None] | None = None
    decisions: Decisions | None = None
    artifacts: Artifacts | None = None
    learning: Learning | None = None
    gate: Any = None
    approvals: Any = None
    contacts: Any = None


@dataclass(frozen=True)
class SetupField:
    """One thing a setup sheet asks for (Q-PLUG2): ``kind`` is text, secret, choice, or bool. A secret goes straight
    to the Keychain and is never shown again: its ``value`` says only "stored", or "" when there's none."""

    key: str
    label: str
    kind: str = "text"
    value: Any = ""
    help: str = ""
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Setup:
    """A capability's setup sheet (Q-PLUG2): what it needs in plain words, the fields to fill in, and links to open
    (System Settings panes, or a web page such as Google's app passwords). The doctor's checks show beside it."""

    intro: str
    fields: tuple[SetupField, ...] = ()
    links: tuple[tuple[str, str], ...] = ()


class SetupError(RuntimeError):
    """What the owner filled in couldn't be used; the message says what to fix."""


class Plugin(ABC):
    name: ClassVar[str]
    title: ClassVar[str]

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @abstractmethod
    def actions(self) -> list[Action]: ...

    def help(self) -> str:
        return ""

    def state(self) -> str:
        """A short summary for the brain: counts and names, never personal values."""
        return ""

    def brief(self, since: datetime) -> BriefSection | None:
        return None

    def watch(self, since: datetime) -> list[Event]:
        return []

    def metrics(self) -> list[Metric]:
        return []

    def models(self) -> list[str]:
        return []

    def doctor(self) -> list[Check]:
        return []

    def setup(self) -> Setup | None:
        """The capability's setup sheet; ``None`` for one whose checks say all it needs."""
        return None

    def configure(self, values: Mapping[str, Any]) -> str:
        """Apply what the owner filled in on the setup sheet, by field key; returns what to tell them. Secrets go only
        to the Keychain. Raises ``SetupError`` with what to fix, having changed nothing."""
        raise SetupError(f"{self.title} has nothing to fill in; its checks say what it needs.")


class EntryPointLike(Protocol):
    name: str

    def load(self) -> Any: ...


@dataclass(frozen=True)
class Loaded:
    plugins: list[Plugin]
    warnings: list[str]


def load_plugins(
    names: Sequence[str],
    ctx: PluginContext,
    *,
    builtin: Mapping[str, str | type[Plugin]],
    entry_points: Callable[[], Iterable[EntryPointLike]] | None = None,
) -> Loaded:
    """Load the capabilities named in ``plugins:``, in order. Failures become warnings, never exceptions."""
    find_entry_points = entry_points or (lambda: importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    installed: dict[str, EntryPointLike] | None = None
    plugins: list[Plugin] = []
    warnings: list[str] = []
    for name in names:
        if any(plugin.name == name for plugin in plugins):
            warnings.append(f"'{name}' is listed twice in `plugins:`; it was loaded once.")
            continue
        try:
            target = builtin.get(name)
            if target is None:
                if installed is None:
                    installed = {point.name: point for point in find_entry_points()}
                point = installed.get(name)
                if point is None:
                    known = ", ".join(sorted({*builtin, *installed})) or "none"
                    warnings.append(
                        f"No capability named '{name}' is installed. Check `plugins:` in config/assistant.yaml "
                        f"(available: {known})."
                    )
                    continue
                target = point.load()
            cls = _import(target) if isinstance(target, str) else target
            plugins.append(_start(cls, name, ctx))
        except Exception as exc:
            warnings.append(f"The '{name}' capability failed to load and was skipped: {exc}")
            log.debug("Capability %s failed to load", name, exc_info=True)
    return Loaded(plugins, warnings)


def normalize(text: str) -> str:
    """Collapse spaces, straighten apostrophes, and drop surrounding punctuation, for quick-pattern matching."""
    return " ".join(text.replace("\u2019", "'").replace("\u2018", "'").split()).strip(" .!?,;")


_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_PHRASES = {"a": 1, "an": 1, "a single": 1, "a couple": 2, "a couple of": 2, "a pair of": 2, "a dozen": 12}


def number(text: str) -> int | None:
    """Read a count from digits or words ("3", "three", "twenty-one", "a couple"); ``None`` when it isn't one.

    Vague amounts such as "a few" or "some" return ``None`` on purpose, so the caller asks instead of guessing.
    """
    clean = " ".join(text.lower().replace("-", " ").split()).strip(".,!? ")
    if re.fullmatch(r"\d{1,7}", clean):
        return int(clean)
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", clean):
        return int(clean.replace(",", ""))
    if clean in _PHRASES:
        return _PHRASES[clean]
    words = [word for word in clean.split() if word != "and"]
    if not words:
        return None
    total = current = 0
    for word in words:
        if word in _UNITS:
            current += _UNITS[word]
        elif word in _TENS:
            current += _TENS[word]
        elif word == "hundred":
            current = (current or 1) * 100
        elif word == "thousand":
            total += (current or 1) * 1000
            current = 0
        else:
            return None
    return total + current


def _import(target: str) -> Any:
    module_name, _, attribute = target.partition(":")
    if not attribute:
        raise ValueError(f"Built-in capability {target!r} must be written as 'module:Class'.")
    return getattr(importlib.import_module(module_name), attribute)


def _start(cls: Any, name: str, ctx: PluginContext) -> Plugin:
    if not (isinstance(cls, type) and issubclass(cls, Plugin)):
        raise TypeError(f"{cls!r} isn't a Plugin subclass.")
    if not _PLUGIN_NAME.match(name):
        raise ValueError(f"'{name}' isn't a valid capability name; use lower case letters, digits, and underscores.")
    if getattr(cls, "name", None) != name:
        raise ValueError(f"its class says its name is {getattr(cls, 'name', None)!r}, but it was loaded as '{name}'.")
    if not getattr(cls, "title", ""):
        raise ValueError("it has no title.")
    plugin = cls(ctx)
    ids = [action.id for action in plugin.actions()]
    duplicates = sorted({action_id for action_id in ids if ids.count(action_id) > 1})
    if duplicates:
        raise ValueError(f"it declares these action IDs more than once: {', '.join(duplicates)}.")
    return plugin
