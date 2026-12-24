"""The Mac app's API (Q-APP2, Q-APP3, Q-APP6, Q-LOC1, Q-NOTE3, Q-TASK3, Q-TASK4, Q-PLUG1; phase Q7): what the app shows
and changes, as JSON, from the core that holds it, so the app keeps no logic of its own (build-prompt-qwen.md).

Every route is under ``/api/app/`` on the voice server, for this Mac only, with the per-launch token; the server checks
both before a handler runs (``voice/server.py``).

- ``GET summary?after=N&notify=1``, about once a second: the state for the menu bar (Q-APP2), what Qwen is working
  on, what waits for approval, what the wake listener needs, and the notifications after N. It also marks the app as
  connected, so notifications go to the app instead of a banner while it says it may post them (``core/notify.py``).
- ``GET tasks``: tasks with their steps, the long actions running, the schedules, and what waits for approval.
  ``POST tasks`` ``{"id", "action"}``: cancel, pause, resume, start (now), approve, decline, or priority (with
  ``"priority"``); ``POST schedules`` ``{"id", "action"}``: cancel or resume.
- ``GET personas``, with Kokoro's voices; ``POST personas`` ``{"slug"}`` switches to one, from the next sentence
  (Q-PERS1); ``POST personas/save`` ``{"slug", "name", "role", "style", "builtin", "new"}`` creates or edits one;
  ``POST personas/duplicate`` ``{"from", "slug", "name"}``; ``POST personas/recording?slug=&rights=&transcript=``
  with the audio as the body keeps a recording of a voice (Q-PERS2); ``POST personas/forget`` ``{"slug"}`` deletes
  it; ``POST personas/preview`` ``{"slug", "builtin"}`` answers a sample of that voice as base64 WAV.
- ``GET setup?name=mail`` is a capability's setup sheet (Q-PLUG2), with its checks; ``POST setup`` ``{"name",
  "values"}`` applies it. A sheet works for a capability that's turned off, so it can be set up before it's on.
- ``GET capabilities`` (``?check=1`` runs each one's own checks, as the doctor does); ``POST capabilities``
  ``{"name", "on"}`` turns one on or off in ``plugins:``.
- ``GET memory``: the notes, where each came from, and learning's suggestions; ``POST memory`` ``{"forget": id}`` or
  ``{"suggestion": n, "accept": true}``.
- ``GET settings``: the settings the app may change (``EDITABLE``), and the gatekeeper's rules; ``POST settings``
  ``{"values": {"voice.wake_threshold": 0.4}}``; ``POST rules`` ``{"text": "always check with me before texting
  anyone but Mom"}`` or ``{"remove": position}``.
- ``POST location`` ``{"latitude", "longitude", "accuracy", "place"}``: the Mac's position from Core Location (Q-LOC1).
- ``POST restart``: the voice server stops so that whatever runs it (the app, or launchd) starts it again.

Guarantees:
- Changes go through the code the conversation and Terminal use: the task store, the schedules, personas, memory,
  learning, and the gate's rules; the executor is woken after a task changes.
- Only the settings in ``EDITABLE`` can be changed here, each checked against its kind and range, then written in
  place with the owner's comments kept (``core/yamledit.py``); an edit that leaves assistant.yaml invalid is undone
  and refused with the reason. ``gate.deny`` (purchases) isn't editable here on purpose: it changes in the file only.
- What the running server can't apply at once (settings and capabilities) answers ``"restart": true``; the app then
  restarts the server. Personas, rules, the location, and setup sheets apply at once.
- A secret typed into a setup sheet goes only to the Keychain (through the capability's ``configure``); it's never
  answered back, logged, or written to a file.
- Problems are ``AppApiError``: a status and a plain sentence that says what to do.

Security assumptions: as the voice server's: only programs on this Mac with the token reach this. The location
arrives exact and stays on the Mac (``data/location.json``, chmod 600); it leaves only rounded (``core/location.py``).
"""

from __future__ import annotations

import base64
import importlib.metadata
import importlib.util
import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from typing import Any

from ..core.fsutil import write_atomic
from ..core.gate import parse_rule
from ..core.location import LocationError, save_fix
from ..core.notify import AppNotices
from ..core.plugin import ENTRY_POINT_GROUP, Check, PluginContext, SetupError, _import
from ..core.services import BUILTIN_PLUGINS, Services
from ..core.settings import ConfigError, load_settings
from ..core.taskstore import URGENT, TaskError, TaskRecord
from ..core.yamledit import YamlEditError, set_scalar, set_value
from .persona import (
    KOKORO_VOICES,
    duplicate_persona,
    forget_recording,
    list_personas,
    load_persona,
    persona_path,
    save_persona,
    save_recording,
)
from .wakeword import model_target

log = logging.getLogger(__name__)

CHECK_SECONDS = 15.0
RESTART_DELAY = 0.3
TITLES = {"jobs": "Jobs", "research": "Research", "mail": "Email and calendar", "messages": "Messages",
          "errands": "Errands", "images": "Images", "weather": "Weather", "mcp": "MCP servers"}
STEP_TEXT = 4000


class AppApiError(Exception):
    """A request the API refuses; ``status`` is the HTTP status, and the message says what to do."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Editable:
    """A setting the app may change: its dotted key in assistant.yaml, how it's shown, and what it may be."""

    key: str
    label: str
    group: str
    kind: str
    low: float | None = None
    high: float | None = None
    step: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""


EDITABLE = (
    Editable("voice.wake_word", "Wake phrase", "Waking", "choice", choices=("off", "qwen_wake_up", "hey_jarvis"),
             help="qwen_wake_up once it's trained (assistant wakeword train)."),
    Editable("voice.wake_threshold", "Wake threshold", "Waking", "number", 0.05, 0.95, 0.05,
             help="Lower hears the phrase more easily, and wakes by mistake more often."),
    Editable("lifecycle.doze_after_minutes", "Doze after (minutes)", "Sleeping", "number", 0.5, 60, 0.5),
    Editable("lifecycle.sleep_after_minutes", "Then sleep after (minutes)", "Sleeping", "number", 1, 720, 1),
    Editable("lifecycle.on_battery", "Background work on battery", "Sleeping", "choice", choices=("wait", "allow")),
    Editable("announce.listen_seconds", "Wait for an answer (seconds)", "Announcements", "number", 0, 300, 5),
    Editable("announce.quiet_hours", "Quiet hours", "Announcements", "text",
             help="Two 24-hour times, such as 22:00-07:00; empty for none."),
    Editable("announce.focus", "The Mac's Focus counts as quiet hours", "Announcements", "bool",
             help="Reading the Focus needs Full Disk Access for the Qwen app."),
    Editable("brain.model", "Conversation models", "Models", "list", help="Tried in order."),
    Editable("brain.lookup_seconds", "Lookup budget (seconds)", "Models", "number", 1, 30, 1),
    Editable("planner.model", "Planning models", "Models", "list", help="Tried in order."),
    Editable("gate.ask", "Always ask before", "The gatekeeper", "list",
             help="Kinds such as message.send, email.send, calendar.add, web.submit."),
    Editable("gate.confidence", "Ask when less sure than", "The gatekeeper", "number", 0, 1, 0.05),
    Editable("gate.message_wait_seconds", "Wait before sending a message (seconds)", "The gatekeeper", "number", 0,
             60, 1),
    Editable("gate.approval_minutes", "Wait for an approval (minutes)", "The gatekeeper", "number", 1, 240, 1),
)
_BY_KEY = {item.key: item for item in EDITABLE}


class AppApi:
    """The routes above, on the services of the voice server ``server`` runs (see the module)."""

    def __init__(self, services: Services, server: Any, notices: AppNotices) -> None:
        self.services, self.server, self.notices = services, server, notices
        self._edit = threading.Lock()
        self._listening_modules: bool | None = None
        self.routes: dict[tuple[str, str], Callable[[Mapping[str, Any], Mapping[str, str]], dict[str, Any]]] = {
            ("GET", "/api/app/summary"): lambda _body, query: self.summary(query),
            ("GET", "/api/app/tasks"): lambda _body, _query: self.tasks(),
            ("POST", "/api/app/tasks"): lambda body, _query: self.task_action(body),
            ("POST", "/api/app/schedules"): lambda body, _query: self.schedule_action(body),
            ("GET", "/api/app/personas"): lambda _body, _query: self.personas(),
            ("POST", "/api/app/personas"): lambda body, _query: self.use_persona(body),
            ("POST", "/api/app/personas/save"): lambda body, _query: self.save_persona(body),
            ("POST", "/api/app/personas/duplicate"): lambda body, _query: self.duplicate_persona(body),
            ("POST", "/api/app/personas/recording"): lambda body, query: self.keep_recording(body, query),
            ("POST", "/api/app/personas/forget"): lambda body, _query: self.forget_recording(body),
            ("POST", "/api/app/personas/preview"): lambda body, _query: self.preview(body),
            ("GET", "/api/app/setup"): lambda _body, query: self.setup_sheet(query.get("name", "")),
            ("POST", "/api/app/setup"): lambda body, _query: self.set_up(body),
            ("GET", "/api/app/capabilities"): lambda _body, query: self.capabilities(query),
            ("POST", "/api/app/capabilities"): lambda body, _query: self.set_capability(body),
            ("GET", "/api/app/memory"): lambda _body, _query: self.memory(),
            ("POST", "/api/app/memory"): lambda body, _query: self.memory_action(body),
            ("GET", "/api/app/settings"): lambda _body, _query: self.settings(),
            ("POST", "/api/app/settings"): lambda body, _query: self.change_settings(body),
            ("POST", "/api/app/rules"): lambda body, _query: self.rule_action(body),
            ("POST", "/api/app/location"): lambda body, _query: self.location(body),
            ("POST", "/api/app/restart"): lambda _body, _query: self.restart(),
        }

    def call(self, method: str, route: str, body: Mapping[str, Any], query: Mapping[str, str]) -> dict[str, Any]:
        handler = self.routes.get((method, route))
        if handler is None:
            raise AppApiError(404, "There's nothing here.")
        return handler(body, query)

    # The menu bar ---------------------------------------------------------------------------------------------------
    def summary(self, query: Mapping[str, str]) -> dict[str, Any]:
        self.notices.seen(query.get("notify") == "1")
        lifecycle = self.server.lifecycle.snapshot() if self.server.lifecycle is not None else None
        store = self.services.taskstore
        running = store.tasks(("running",), limit=20) if store is not None else []
        actions = [status.name for status in self.services.tasks.snapshot()[0]]
        voice = self.services.settings.voice
        phrase = voice.wake_phrase or ""
        return {
            "name": self.services.settings.name,
            "state": lifecycle["state"] if lifecycle else "on",
            "lifecycle": lifecycle,
            "working": len(running) + len(actions),
            "current": running[0].title if running else actions[0] if actions else "",
            "approvals": len(self._pending()),
            "speaking": bool(self.server.speaking),
            "speech": bool(self.server.speech_ready and callable(getattr(self.server.transcriber, "listen", None))),
            "voice": bool(self.server.voice_ready),
            "persona": voice.persona,
            "wake": {"word": phrase, "threshold": voice.wake_threshold,
                     "ready": bool(phrase) and model_target(phrase, self.services.home) is not None
                     and self._can_listen()},
            "notifications": self.notices.after(_whole(query.get("after"), 0)),
            "last": self.notices.last_id,
        }

    # Tasks and schedules (Q-TASK3, Q-TASK4) -------------------------------------------------------------------------
    def tasks(self) -> dict[str, Any]:
        store, schedules = self.services.taskstore, self.services.schedules
        running, waiting, finished = self.services.tasks.snapshot()
        return {
            "tasks": [_task(record) for record in (store.tasks(limit=50) if store is not None else [])],
            "actions": [{"name": status.name, "state": status.state, "say": status.result.say if status.result else ""}
                        for status in [*running, *waiting, *finished[-10:]]],
            "schedules": [{"id": item.id, "title": item.title, "said": item.said, "next": item.next_run or "",
                           "last": item.last_run or "", "on": item.enabled, "builtin": bool(item.builtin)}
                          for item in (schedules.schedules(everything=True) if schedules is not None else [])],
            "approvals": self._pending(),
        }

    def task_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        store = self.services.taskstore
        task_id, action = _whole(body.get("id"), 0), str(body.get("action") or "")
        if store is None or task_id <= 0:
            raise AppApiError(400, "Send the task's id.")
        if action in ("approve", "decline"):
            reply = self.server.conversation.decide(f"task {task_id}", action == "approve")
            return {"say": reply.say, "task": _task(store.get(task_id)) if store.get(task_id) else None}
        try:
            if action == "cancel":
                record = store.cancel(task_id)
            elif action == "pause":
                record = store.pause(task_id)
            elif action == "resume":
                record = store.resume(task_id)
            elif action == "start":
                record = store.start_now(task_id)
            elif action == "priority":
                record = store.reprioritize(task_id, max(-URGENT, min(URGENT, _whole(body.get("priority"), 0))))
            else:
                raise AppApiError(400, "Say cancel, pause, resume, start, approve, decline, or priority.")
        except TaskError as exc:
            raise AppApiError(409, str(exc)) from None
        if self.services.executor is not None:
            self.services.executor.kick()
        later = {"cancel": "; it stops after the step it's on", "pause": "; it pauses after the step it's on"}
        return {"say": f"Task {record.id} is {record.status}{later.get(record.requested, '')}.", "task": _task(record)}

    def schedule_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        schedules, number, action = self.services.schedules, _whole(body.get("id"), 0), str(body.get("action") or "")
        if schedules is None or action not in ("cancel", "resume"):
            raise AppApiError(400, "Send a schedule's id, and cancel or resume.")
        found = (schedules.cancel if action == "cancel" else schedules.resume)(number)
        if found is None:
            raise AppApiError(404, f"There's no schedule {number}.")
        return {"say": f"Schedule {found.id} is {'on' if found.enabled else 'off'}.", "on": found.enabled}

    # Personas (Q-PERS1 to Q-PERS3, Q-CONV4) ---------------------------------------------------------------------
    def personas(self) -> dict[str, Any]:
        home = self.services.home
        settings = self._fresh()
        cloning = getattr(self.server.speaker, "cloner", None) is not None
        found = []
        for slug in list_personas(home):
            try:
                persona = load_persona(home, slug)
            except ConfigError as exc:
                found.append({"slug": slug, "name": slug, "role": "", "style": "", "voice": "", "builtin": "",
                              "recording": False, "rights": "", "transcript": "", "cloned": False,
                              "problem": str(exc), "outdated": ""})
                continue
            voice = persona.settings.voice
            found.append({"slug": slug, "name": persona.name, "role": persona.settings.role_prompt,
                          "style": persona.settings.reply_style, "voice": persona.voice(settings.voice.kokoro_voice),
                          "builtin": voice.builtin, "recording": persona.recording is not None,
                          "rights": voice.rights, "transcript": voice.transcript,
                          "cloned": persona.recording is not None and cloning, "problem": "",
                          "outdated": persona.needs_update(persona_path(home, slug))})
        return {"active": settings.voice.persona, "running": self.services.settings.voice.persona,
                "voices": list(KOKORO_VOICES), "personas": found}

    def use_persona(self, body: Mapping[str, Any]) -> dict[str, Any]:
        persona = self._persona(str(body.get("slug") or "").strip())
        self._write([("voice.persona", persona.slug)])
        self._apply(persona)
        return {"say": f"Qwen speaks as {persona.name} from the next sentence.", "restart": False}

    def save_persona(self, body: Mapping[str, Any]) -> dict[str, Any]:
        slug = str(body.get("slug") or "").strip()
        try:
            persona = save_persona(self.services.home, slug, name=str(body.get("name") or ""),
                                   role=str(body.get("role") or ""), style=str(body.get("style") or ""),
                                   builtin=str(body.get("builtin") or ""), new=bool(body.get("new")))
        except ConfigError as exc:
            raise AppApiError(400, str(exc)) from None
        self._apply_if_active(persona)
        return {"say": f"Saved {persona.name}.", **self.personas()}

    def duplicate_persona(self, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            persona = duplicate_persona(self.services.home, str(body.get("from") or ""),
                                        str(body.get("slug") or "").strip(), str(body.get("name") or ""))
        except ConfigError as exc:
            raise AppApiError(400, str(exc)) from None
        return {"say": f"Made {persona.name}, a copy to change as you like.", **self.personas()}

    def keep_recording(self, body: Mapping[str, Any], query: Mapping[str, str]) -> dict[str, Any]:
        audio = body.get("audio")
        if not isinstance(audio, bytes):
            raise AppApiError(400, "Send the recording itself as the body, with its audio Content-Type.")
        slug = query.get("slug", "")
        try:
            persona = save_recording(self.services.home, slug, audio, str(body.get("type") or ""),
                                     query.get("rights", ""), query.get("transcript", ""))
        except ConfigError as exc:
            raise AppApiError(400, str(exc)) from None
        self.services.log.record("app", "recording", persona=slug, size=len(audio))
        self._apply_if_active(persona)
        cloning = getattr(self.server.speaker, "cloner", None) is not None
        then = ("It speaks in this voice once the cloned voice has loaded." if cloning else
                "It keeps its built-in voice until voice cloning is set up (voice.cloning_model).")
        return {"say": f"Kept the recording for {persona.name}. {then}", **self.personas()}

    def forget_recording(self, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            persona = forget_recording(self.services.home, str(body.get("slug") or ""))
        except ConfigError as exc:
            raise AppApiError(400, str(exc)) from None
        self._apply_if_active(persona)
        return {"say": f"Deleted the recording; {persona.name} speaks with a built-in voice.", **self.personas()}

    def preview(self, body: Mapping[str, Any]) -> dict[str, Any]:
        speaker = self.server.speaker
        if speaker is None:
            raise AppApiError(409, "Qwen has no voice set up (voice.speak_replies, and Kokoro installed).")
        slug = str(body.get("slug") or self._fresh().voice.persona)
        persona = self._persona(slug)
        builtin = str(body.get("builtin") or "")
        if builtin and builtin not in KOKORO_VOICES:
            raise AppApiError(400, f"{builtin!r} isn't one of Kokoro's voices.")
        text = f"Hello, I'm {persona.name}. This is how I sound."
        voice = builtin or persona.voice(self.services.settings.voice.kokoro_voice)
        recording = None if builtin else persona.recording
        if hasattr(speaker, "preview"):
            audio = speaker.preview(text, voice=voice, recording=recording,
                                    transcript=persona.settings.voice.transcript)
        else:
            audio = speaker.wav(text)
        if not audio:
            raise AppApiError(503, "The voice isn't ready yet; try again in a moment.")
        cloned = recording is not None and getattr(speaker, "cloner", None) is not None
        return {"wav": base64.b64encode(audio).decode("ascii"), "voice": voice, "cloned": cloned}

    def _persona(self, slug: str) -> Any:
        try:
            return load_persona(self.services.home, slug)
        except ConfigError as exc:
            raise AppApiError(400, str(exc)) from None

    def _apply_if_active(self, persona: Any) -> None:
        if persona.slug == self.services.settings.voice.persona:
            self._apply(persona)

    def _apply(self, persona: Any) -> None:
        """Speak as ``persona`` now (Q-PERS1): the brain from the next turn, the voice from the next sentence."""
        conversation = self.server.conversation
        if callable(getattr(conversation, "use_persona", None)):
            conversation.use_persona(role=persona.settings.role_prompt, style=persona.settings.reply_style)
        speaker = self.server.speaker
        voice = persona.voice(self.services.settings.voice.kokoro_voice)
        if callable(getattr(speaker, "use", None)):
            speaker.use(voice=voice, recording=persona.recording, transcript=persona.settings.voice.transcript)
        elif speaker is not None and hasattr(speaker, "voice"):
            speaker.voice = voice
        self.services.settings.voice.persona = persona.slug

    # Capabilities and their setup sheets (Q-PLUG1, Q-PLUG2) ---------------------------------------------------------
    def capabilities(self, query: Mapping[str, str]) -> dict[str, Any]:
        settings = self._fresh()
        loaded = {plugin.name: plugin for plugin in self.services.plugins}
        names = list(dict.fromkeys([*BUILTIN_PLUGINS, *_installed(), *settings.plugins]))
        checks = self._checks(loaded) if query.get("check") == "1" else {}
        found = []
        for name in names:
            plugin = loaded.get(name)
            problems = [warning for warning in self.services.warnings if f"'{name}'" in warning]
            title = plugin.title if plugin is not None else TITLES.get(name, name.title())
            found.append({"name": name, "title": title, "on": name in settings.plugins, "running": plugin is not None,
                          "builtin": name in BUILTIN_PLUGINS, "problem": problems[0] if problems else "",
                          "checks": checks.get(name, [])})
        return {"capabilities": found, "checked": query.get("check") == "1"}

    def set_capability(self, body: Mapping[str, Any]) -> dict[str, Any]:
        name, on = str(body.get("name") or ""), bool(body.get("on"))
        known = {*BUILTIN_PLUGINS, *_installed()}
        if name not in known:
            raise AppApiError(404, f"There's no capability called {name!r}.")
        current = list(self._fresh().plugins)
        wanted = [item for item in current if item != name or on]
        if on and name not in wanted:
            wanted.append(name)
        if wanted != current:
            self._write([("plugins", wanted)])
        running = any(plugin.name == name for plugin in self.services.plugins)
        return {"say": f"{TITLES.get(name, name.title())} is {'on' if on else 'off'} once Qwen restarts.",
                "restart": running != on}

    def setup_sheet(self, name: str) -> dict[str, Any]:
        plugin = self._capability(name)
        sheet = plugin.setup()
        checks: list[dict[str, Any]] = []
        try:
            checks = [asdict(check) for check in plugin.doctor()]
        except Exception as exc:
            failed = Check(name, False, f"its check failed ({type(exc).__name__})", "See the voice server's log.")
            checks = [asdict(failed)]
        intro = sheet.intro if sheet is not None else (plugin.help() or f"{plugin.title} needs nothing filled in here; "
                                                                         "its checks say what it needs.")
        return {"name": name, "title": plugin.title, "intro": intro,
                "fields": [{**asdict(field), "choices": list(field.choices)}
                           for field in (sheet.fields if sheet else ())],
                "links": [{"label": label, "url": url} for label, url in (sheet.links if sheet else ())],
                "checks": checks}

    def set_up(self, body: Mapping[str, Any]) -> dict[str, Any]:
        name, values = str(body.get("name") or ""), body.get("values")
        if not isinstance(values, Mapping):
            raise AppApiError(400, "Send values: what was filled in, by field.")
        plugin = self._capability(name)
        try:
            said = plugin.configure(values)
        except SetupError as exc:
            raise AppApiError(400, str(exc)) from None
        except ConfigError as exc:
            raise AppApiError(400, f"Nothing was changed: {exc}") from None
        return {"say": said, **self.setup_sheet(name)}

    def _capability(self, name: str) -> Any:
        """The running capability, or, for one that's off, one made just for its setup sheet."""
        for plugin in self.services.plugins:
            if plugin.name == name:
                return plugin
        target = BUILTIN_PLUGINS.get(name)
        if target is None:
            points = [point for point in _entry_points() if point.name == name]
            if not points:
                raise AppApiError(404, f"There's no capability called {name!r}.")
            target = points[0].load()
        try:
            cls = _import(target) if isinstance(target, str) else target
            return cls(PluginContext(home=self.services.home.root, log=self.services.log))
        except Exception as exc:
            raise AppApiError(409, f"{TITLES.get(name, name)} couldn't load ({type(exc).__name__}); is it installed?") \
                from None

    # Memory (Q-APP3) ------------------------------------------------------------------------------------------------
    def memory(self) -> dict[str, Any]:
        memory, learning = self.services.memory, self.services.learning
        notes = memory.all() if memory is not None else []
        return {"enabled": memory is not None, "learning": learning is not None,
                "notes": [{"id": note.id, "text": note.text, "source": note.source, "created": note.created}
                          for note in notes],
                "suggestions": [{"n": item["n"], "text": item["text"]} for item in learning.pending()]
                if learning is not None else []}

    def memory_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        memory, learning = self.services.memory, self.services.learning
        if "forget" in body:
            if memory is None or not memory.forget(_whole(body.get("forget"), 0)):
                raise AppApiError(404, "That note isn't in Qwen's memory any more.")
            return {"say": "Forgotten."}
        if "suggestion" in body:
            if learning is None:
                raise AppApiError(409, "Learning is off (learning.enabled in assistant.yaml).")
            reply = learning.decide("accept" if body.get("accept") else "dismiss", _whole(body.get("suggestion"), 0))
            return {"say": reply.say}
        raise AppApiError(400, "Send forget with a note's id, or suggestion with accept true or false.")

    # Settings and the gatekeeper's rules (Q-APP3, Q-SAFE1) ----------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        settings = self._fresh()
        rules = self.services.gate.rules.all() if self.services.gate is not None else []
        return {"settings": [{**asdict(item), "choices": list(item.choices), "value": _read(settings, item.key)}
                             for item in EDITABLE],
                "rules": [{"position": index, "text": f"Check with you {rule.describe()}"}
                          for index, rule in enumerate(rules)],
                "home": str(self.services.home.root)}

    def change_settings(self, body: Mapping[str, Any]) -> dict[str, Any]:
        values = body.get("values")
        if not isinstance(values, Mapping) or not values:
            raise AppApiError(400, "Send values: the settings to change, by name.")
        changes = []
        for key, value in values.items():
            item = _BY_KEY.get(str(key))
            if item is None:
                raise AppApiError(400, f"{key} can't be changed from the app; edit assistant.yaml instead.")
            changes.append((item.key, _checked(item, value)))
        self._write(changes)
        return {"say": "Saved; Qwen restarts to use it.", "restart": True, **self.settings()}

    def rule_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        rules = self.services.gate.rules if self.services.gate is not None else None
        if rules is None:
            raise AppApiError(409, "The gatekeeper isn't running.")
        if "remove" in body:
            dropped = rules.discard(_whole(body.get("remove"), -1))
            if dropped is None:
                raise AppApiError(404, "That rule isn't there any more.")
            return {"say": f"Removed: check with you {dropped.describe()}.", **self.settings()}
        parsed = parse_rule(str(body.get("text") or ""))
        if parsed is None:
            raise AppApiError(400, "I didn't get that rule; try \"always check with me before texting anyone but "
                                   "Mom\".")
        verb, rule = parsed
        if verb == "remove":
            count = rules.remove(rule.kind)
            return {"say": f"Removed {count} rule{'s' if count != 1 else ''} about that.", **self.settings()}
        rules.add(rule)
        return {"say": f"From now on, I'll check with you {rule.describe()}.", **self.settings()}

    # The Mac's location (Q-LOC1, Q-LOC2) ----------------------------------------------------------------------------
    def location(self, body: Mapping[str, Any]) -> dict[str, Any]:
        accuracy = body.get("accuracy")
        try:
            fix = save_fix(self.services.home.location, body.get("latitude"), body.get("longitude"),
                           place=str(body.get("place") or ""), source="app",
                           accuracy=float(accuracy) if isinstance(accuracy, int | float) else None)
        except LocationError as exc:
            raise AppApiError(400, str(exc)) from None
        return {"place": fix["place"]}

    # Restarting -----------------------------------------------------------------------------------------------------
    def restart(self) -> dict[str, Any]:
        stop = getattr(self.server, "request_stop", None)
        if not callable(stop):
            raise AppApiError(409, "This voice server can't restart itself; restart it from Terminal.")
        timer = threading.Timer(RESTART_DELAY, stop)
        timer.daemon = True
        timer.start()
        return {"restarting": True}

    # Inside ---------------------------------------------------------------------------------------------------------
    def _pending(self) -> list[dict[str, str]]:
        try:
            return list(self.server.conversation.pending())
        except Exception:
            log.exception("Listing what waits for approval failed")
            return []

    def _fresh(self) -> Any:
        """assistant.yaml as it is now (it may hold changes the running server applies after a restart)."""
        try:
            return load_settings(self.services.home)
        except ConfigError as exc:
            raise AppApiError(409, str(exc)) from None

    def _write(self, changes: list[tuple[str, Any]]) -> None:
        """Make every change, then check the whole file; if it doesn't load, put it back as it was."""
        path = self.services.home.assistant_yaml
        with self._edit:
            before = path.read_text(encoding="utf-8")
            mode = path.stat().st_mode & 0o777
            try:
                for key, value in changes:
                    (set_value if isinstance(value, list) else set_scalar)(path, key.split("."), value)
                load_settings(self.services.home)
            except (ConfigError, YamlEditError) as exc:
                write_atomic(path, before, mode=mode)
                raise AppApiError(400, f"Nothing was changed: {exc}") from None

    def _checks(self, loaded: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """Each running capability's own checks, side by side, for at most ``CHECK_SECONDS``."""
        found: dict[str, list[dict[str, Any]]] = {}

        def check(name: str, plugin: Any) -> None:
            try:
                found[name] = [asdict(item) for item in plugin.doctor()]
            except Exception as exc:
                found[name] = [asdict(Check(name, False, f"its check failed ({type(exc).__name__})",
                                            "See the voice server's log."))]

        pool = ThreadPoolExecutor(max_workers=max(1, len(loaded)), thread_name_prefix="app-check")
        futures = [pool.submit(check, name, plugin) for name, plugin in loaded.items()]
        wait(futures, timeout=CHECK_SECONDS)
        pool.shutdown(wait=False, cancel_futures=True)
        for name in loaded:
            found.setdefault(name, [asdict(Check(name, False, "its check is taking too long",
                                                 "Try again, or run `assistant doctor` in Terminal."))])
        return found

    def _can_listen(self) -> bool:
        if self._listening_modules is None:
            self._listening_modules = all(importlib.util.find_spec(module) is not None
                                          for module in ("openwakeword", "sounddevice"))
        return self._listening_modules


def _task(record: TaskRecord | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {"id": record.id, "title": record.title, "goal": record.goal, "status": record.status,
            "priority": record.priority, "progress": record.progress, "question": record.question,
            "note": record.note, "late": record.late, "deferred": record.deferred, "requested": record.requested,
            "say": record.say, "show": record.show[:STEP_TEXT], "created": record.created, "updated": record.updated,
            "steps": [{"action": step.action, "why": step.why, "status": step.status, "say": step.say[:STEP_TEXT]}
                      for step in record.steps]}


def _installed() -> list[str]:
    """The capabilities installed as plug-ins (entry points), by name."""
    return sorted(point.name for point in _entry_points())


def _entry_points() -> list[Any]:
    try:
        return list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception:
        log.exception("Listing the installed plug-ins failed")
        return []


def _read(settings: Any, key: str) -> Any:
    value = settings
    for part in key.split("."):
        value = getattr(value, part)
    if key == "voice.wake_word":
        return settings.voice.wake_phrase or "off"
    return list(value) if isinstance(value, list | tuple) else value


def _checked(item: Editable, value: Any) -> Any:
    """``value`` as ``item``'s kind, or ``AppApiError`` saying what it must be."""
    if item.kind == "bool":
        if not isinstance(value, bool):
            raise AppApiError(400, f"{item.label} is on or off.")
        return value
    if item.kind == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise AppApiError(400, f"{item.label} must be a number.")
        if (item.low is not None and value < item.low) or (item.high is not None and value > item.high):
            raise AppApiError(400, f"{item.label} must be from {item.low:g} to {item.high:g}.")
        return int(value) if float(value).is_integer() else float(value)
    if item.kind == "list":
        if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
            raise AppApiError(400, f"{item.label} is a list of names.")
        return [part.strip() for part in value if part.strip()]
    text = " ".join(str(value).split()) if isinstance(value, str) else None
    if text is None or (item.kind == "choice" and text not in item.choices):
        allowed = ", ".join(item.choices) if item.choices else "text"
        raise AppApiError(400, f"{item.label} must be {allowed}.")
    return text


def _whole(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
