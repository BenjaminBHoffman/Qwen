"""The routes: ``/api/...`` for the Mac app (token-checked, http.py) and ``/remote...`` for paired devices.

Everything the app shows comes from here, and every change it makes goes through the same code the conversation
uses, so the app holds no logic of its own and the core can be tested without it.
"""

from __future__ import annotations

import base64
import inspect
import logging
from dataclasses import asdict
from importlib import resources
from typing import Any

from .. import settings as settings_module
from .. import traits
from ..noca.desktop import DesktopError
from ..noca.targets import TargetError
from ..devices import RemoteError, device_cookie, tailscale_hostname
from ..personas import BUILTIN_VOICES
from ..rules import RuleError
from ..util.procs import run, which
from ..voice import wsproto
from ..voice.speech import SpeechError, to_wav16k
from ..voice.voiceid import VoiceIDError
from ..voice.stream import AudioSession
from ..work import compare
from .core import Core
from .http import HttpError, Request, Response, Router, Server

log = logging.getLogger(__name__)

EDITABLE = {"name", "wake_phrase", "corner", "noca.mac_approval", "lifecycle.doze_after_minutes",
            "lifecycle.sleep_after_minutes", "lifecycle.battery_floor_percent", "work.deliver_to", "models.budget_gb",
            "voice.speech_rate", "voice.wake_threshold", "remote.enabled"}


def build(core: Core) -> Server:
    router = Router()
    api = Api(core)
    for method, path, handler in api.routes():
        router.add(method, path, handler)
    router.add("GET", "/api/health", lambda r: {"ok": True, "name": core.settings.name}, audience="open")
    router.add("GET", "/api/stream", lambda r: None, audience="websocket")
    remote = RemoteRoutes(core)
    router.add("GET", "/remote", remote.page, audience="remote-open")
    router.add("GET", "/remote/<asset>", remote.asset, audience="remote-open")
    router.add("POST", "/remote/pair", remote.pair, audience="remote-open")
    router.add("GET", "/remote/api/status", remote.status, audience="remote")
    router.add("POST", "/remote/api/turn", remote.turn, audience="remote")
    router.add("POST", "/remote/api/decide", remote.decide, audience="remote")

    def websocket(handler: Any) -> None:
        try:
            socket = wsproto.upgrade(handler)
        except wsproto.WebSocketError as exc:
            raise HttpError(400, str(exc)) from None
        AudioSession(core, socket).run()

    return Server(router, port=core.settings.port, token=core.home.token, remote=lambda: core.remote,
                  websocket=websocket)


class Api:
    def __init__(self, core: Core) -> None:
        self.core = core

    def routes(self) -> list[tuple[str, str, Any]]:
        return [
            ("GET", "/api/summary", self.summary),
            ("POST", "/api/wake", self.wake), ("POST", "/api/doze", self.doze), ("POST", "/api/sleep", self.sleep),
            ("GET", "/api/speaking", self.speaking),
            ("POST", "/api/say", self.say),
            ("GET", "/api/live", self.live_status), ("POST", "/api/live", self.set_live),
            ("POST", "/api/live/ask", self.live_ask),
            ("GET", "/api/projects", self.projects), ("POST", "/api/projects", self.new_project),
            ("GET", "/api/projects/<pid>", self.project),
            ("POST", "/api/projects/<pid>/<action>", self.project_action),
            ("POST", "/api/approvals/<aid>", self.decide),
            ("POST", "/api/coders/compare", self.compare), ("GET", "/api/coders/compare/<group>", self.compare_report),
            ("POST", "/api/notices/<eid>/ack", self.ack),
            ("GET", "/api/personas", self.personas), ("POST", "/api/personas", self.save_persona),
            ("POST", "/api/personas/<slug>/use", self.use_persona),
            ("POST", "/api/personas/<slug>/duplicate", self.duplicate_persona),
            ("POST", "/api/personas/<slug>/delete", self.delete_persona),
            ("POST", "/api/personas/<slug>/clip", self.persona_clip),
            ("GET", "/api/personas/<slug>/preview", self.preview),
            ("POST", "/api/personas/<slug>/design", self.design_voice),
            ("GET", "/api/chat", self.chat),
            ("POST", "/api/chat/clear", self.clear_chat),
            ("POST", "/api/personas/<slug>/traits", self.persona_traits),
            ("POST", "/api/personas/<slug>/grow", self.persona_grow),
            ("POST", "/api/personas/<slug>/changes/keep", self.keep_changes),
            ("POST", "/api/personas/<slug>/changes/reset", self.reset_changes),
            ("POST", "/api/personas/<slug>/changes/<cid>/undo", self.undo_change),
            ("GET", "/api/voiceid", self.voiceid), ("POST", "/api/voiceid/enroll", self.voiceid_enroll),
            ("POST", "/api/voiceid/delete", self.voiceid_delete),
            ("GET", "/api/plugins", self.plugins), ("POST", "/api/plugins", self.add_plugin),
            ("POST", "/api/plugins/<name>/<action>", self.plugin_action),
            ("GET", "/api/devices", self.devices), ("POST", "/api/devices/pair", self.pair),
            ("POST", "/api/devices/<name>/remove", self.remove_device),
            ("POST", "/api/devices/remote", self.set_remote),
            ("POST", "/api/targets/<tid>/<action>", self.target_action),
            ("GET", "/api/workspace", self.workspace),
            ("GET", "/api/settings", self.get_settings), ("POST", "/api/settings", self.set_settings),
            ("GET", "/api/rules", self.rules), ("POST", "/api/rules", self.add_rule),
            ("POST", "/api/rules/<rid>/delete", self.remove_rule), ("POST", "/api/memory/forget", self.forget),
            ("POST", "/api/speak", self.speak), ("POST", "/api/addressed", self.addressed),
            ("POST", "/api/transcribe", self.transcribe), ("POST", "/api/style/reset", self.reset_style),
        ]

    # Home -------------------------------------------------------------------------------------------------------
    def summary(self, request: Request) -> dict[str, Any]:
        core = self.core
        projects = core.store.projects(limit=10)
        current = core.runner.current
        persona = next((p for p in core.personas.list() if p.slug == core.settings.persona), None)
        return {
            "name": core.settings.name, "presence": core.lifecycle.state, "corner": core.settings.corner,
            "persona": {"slug": persona.slug, "name": persona.name} if persona else None,
            "working": current is not None,
            "current": next((_project(p) for p in projects if p.id == current), None),
            "projects": [_project(p) for p in projects],
            "approvals": [asdict(a) for a in core.gate.pending()],
            "notices": [{"id": e.id, "kind": e.kind, "text": e.show, "target": e.target}
                        for e in core.events.notices()],
            "events": [{"id": e.id, "kind": e.kind, "text": e.show, "at": e.at} for e in core.events.recent(8)],
            "models": core.scheduler.status(),
            "voice": {"listening": core.transcriber is not None, "speaking": core.speaker is not None,
                      "problem": str(getattr(getattr(core.speaker, "builtin", None), "voice_problem", "") or "")},
            "capabilities": core.activity.listing(core.plugins.capabilities()),
            "chat_version": core.chat.version,
        }

    def wake(self, request: Request) -> dict[str, Any]:
        body = request.json()
        self.core.lifecycle.wake()
        # The wake listener's microphone has no echo cancellation, so it can hear Qwen's own voice: while the app's
        # stream is up (and hears the same words, through echo cancellation), it only wakes Qwen and never speaks.
        # Before this, its detections of Qwen's own greeting set off another greeting, again and again (decision 33).
        heard_by_the_stream = body.get("source") == "wakeword" and self.core.streams > 0
        if body.get("listen") and not heard_by_the_stream:
            self.core.listening()
        return {"presence": self.core.lifecycle.state}

    def transcribe(self, request: Request) -> dict[str, Any]:
        """Recognize a WAV: ``qwenbot selftest`` checks recognition on a known sentence in Qwen's own voice."""
        if self.core.transcriber is None:
            raise HttpError(503, "Speech recognition isn't installed.")
        return {"text": self.core.transcriber.transcribe(request.body, "audio/wav")}

    def addressed(self, request: Request) -> dict[str, Any]:
        """Whether Qwen would answer these words, heard outside a conversation (``qwenbot selftest`` checks it)."""
        rest = self.core.addressing.named(str(request.json().get("text") or ""))
        return {"for_qwen": rest is not None, "said": rest or ""}

    def doze(self, request: Request) -> dict[str, Any]:
        self.core.lifecycle.doze()
        return {"presence": self.core.lifecycle.state}

    def sleep(self, request: Request) -> dict[str, Any]:
        self.core.lifecycle.sleep()
        return {"presence": self.core.lifecycle.state}

    def speaking(self, request: Request) -> dict[str, Any]:
        return {"speaking": self.core.speaking()}

    def say(self, request: Request) -> dict[str, Any]:
        text = str(request.json().get("text") or "").strip()
        if not text:
            raise HttpError(400, "Say something first.")
        return {"reply": self.core.reply(text, spoken=False)}  # recorded in the Chat tab, as a typed turn

    # Live mode (decision 55) --------------------------------------------------------------------------------------
    def live_status(self, request: Request) -> dict[str, Any]:
        return self.core.live.status()

    def set_live(self, request: Request) -> dict[str, Any]:
        body = request.json()
        if "on" not in body:  # just asking how it is
            return self.core.live.status()
        return {"said": self.core.set_live(bool(body.get("on"))), **self.core.live.status()}

    def live_ask(self, request: Request) -> dict[str, Any]:
        text = str(request.json().get("text") or "").strip()
        if not text:
            raise HttpError(400, "Ask something first.")
        return {"reply": self.core.live_ask(text[:2000])}

    # Projects ---------------------------------------------------------------------------------------------------
    def projects(self, request: Request) -> list[dict[str, Any]]:
        return [_project(p) for p in self.core.store.projects(limit=50)]

    def new_project(self, request: Request) -> dict[str, Any]:
        body = request.json()
        title, brief = str(body.get("title") or "").strip(), str(body.get("brief") or "").strip()
        if not title or len(brief.split()) < 5:
            raise HttpError(400, "Give the project a title and a brief of at least a sentence.")
        return _project(self.core.runner.queue(title, brief))

    def project(self, request: Request) -> dict[str, Any]:
        found = self.core.store.project(request.params["pid"])
        if found is None:
            raise HttpError(404, "There's no such project.")
        return {**_project(found), "design": found.design,
                "milestones": [asdict(m) for m in found.milestones],
                "steps": [asdict(s) for s in self.core.store.steps(found.id, limit=60)]}

    def project_action(self, request: Request) -> dict[str, Any]:
        pid, action = request.params["pid"], request.params["action"]
        runner = self.core.runner
        if action == "pause":
            runner.pause(pid)
        elif action == "resume":
            runner.resume(pid)
        elif action == "cancel":
            runner.cancel(pid)
        elif action == "answer":
            return {"result": runner.answer(pid, str(request.json().get("answer") or ""))}
        else:
            raise HttpError(404, f"Projects can't {action}.")
        return {"ok": True}

    def compare(self, request: Request) -> dict[str, Any]:
        body = request.json()
        coders = body.get("coders") or ["glimmer", "qwen4"]
        try:
            group = compare.start(self.core.runner, str(body.get("title") or "Comparison"),
                                  str(body.get("brief") or ""), [str(c) for c in coders],
                                  separate_available=self.core.settings.models.separate_coder)
        except compare.CompareError as exc:
            raise HttpError(400, str(exc)) from None
        return {"group": group}

    def compare_report(self, request: Request) -> dict[str, Any]:
        try:
            return compare.report(self.core.store, request.params["group"])
        except compare.CompareError as exc:
            raise HttpError(404, str(exc)) from None

    def decide(self, request: Request) -> dict[str, Any]:
        approved = bool(request.json().get("approved"))
        if not self.core.gate.decide(request.params["aid"], approved, by="app"):
            raise HttpError(409, "That was already decided, or it doesn't exist.")
        return {"ok": True}

    def ack(self, request: Request) -> dict[str, Any]:
        self.core.events.heard(int(request.params["eid"]), "ack")
        return {"ok": True}

    # Personas ---------------------------------------------------------------------------------------------------
    def personas(self, request: Request) -> dict[str, Any]:
        return {"active": self.core.settings.persona, "voices": list(BUILTIN_VOICES),
                "cloning": bool(self.core.settings.voice.cloning_model),
                "personas": [self.core.persona_view(p) for p in self.core.personas.list()],
                "dimensions": [{"id": d.id, "group": d.group, "title": d.title, "low": d.low.label,
                                "high": d.high.label, "help": d.help} for d in traits.DIMENSIONS],
                "voice_choices": traits.voice_choices(BUILTIN_VOICES),
                "designed_accents": list(traits.DESIGNED_ACCENTS)}

    def save_persona(self, request: Request) -> dict[str, Any]:
        body = request.json()
        persona = self.core.personas.save(body, new=bool(body.get("new")))
        if persona.slug == self.core.settings.persona:
            self.core.use_persona(persona.slug)
        return self.core.persona_view(persona)

    # The Chat tab (decision 41): this session's transcript, from memory ------------------------------------------
    def chat(self, request: Request) -> dict[str, Any]:
        return self.core.chat.listing()

    def clear_chat(self, request: Request) -> dict[str, Any]:
        self.core.chat.clear()
        return self.core.chat.listing()

    # The Customize panel (decision 39) ----------------------------------------------------------------------------
    def persona_traits(self, request: Request) -> dict[str, Any]:
        values = request.json().get("values")
        if not isinstance(values, dict):
            raise HttpError(400, "Send the sliders as values: {name: number from -1 to 1}.")
        return self.core.persona_view(self.core.set_traits(request.params["slug"], values))

    def persona_grow(self, request: Request) -> dict[str, Any]:
        enabled = request.json().get("enabled")
        if not isinstance(enabled, bool):
            raise HttpError(400, "Send enabled: true or false.")
        persona = self.core.personas.set_grow(request.params["slug"], enabled)
        return self.core.persona_view(persona)

    def keep_changes(self, request: Request) -> dict[str, Any]:
        return self.core.persona_view(self.core.keep_changes(request.params["slug"]))

    def reset_changes(self, request: Request) -> dict[str, Any]:
        persona = self.core.personas.get(request.params["slug"])
        self.core.grow.reset(persona.slug)
        self.core._if_active(persona.slug)
        return self.core.persona_view(persona)

    def undo_change(self, request: Request) -> dict[str, Any]:
        persona = self.core.personas.get(request.params["slug"])
        try:
            self.core.grow.undo(persona.slug, request.params["cid"])
        except LookupError as exc:
            raise HttpError(404, str(exc)) from None
        self.core._if_active(persona.slug)
        return self.core.persona_view(persona)

    def use_persona(self, request: Request) -> dict[str, Any]:
        self.core.use_persona(request.params["slug"])
        return {"active": self.core.settings.persona}

    def duplicate_persona(self, request: Request) -> dict[str, Any]:
        name = str(request.json().get("name") or "").strip()
        return self.core.persona_view(self.core.personas.duplicate(request.params["slug"], name))

    def delete_persona(self, request: Request) -> dict[str, Any]:
        slug = self.core.personas.get(request.params["slug"]).slug
        self.core.personas.delete(slug, active=self.core.settings.persona)
        self.core.grow.forget(slug)
        return {"ok": True}

    def persona_clip(self, request: Request) -> dict[str, Any]:
        persona = self.core.personas.add_clip(request.params["slug"], request.body, request.query.get("type", "wav"),
                                              transcript=request.query.get("transcript", ""),
                                              rights=request.query.get("rights", ""))
        if persona.slug == self.core.settings.persona:
            self.core.use_persona(persona.slug)
        return self.core.persona_view(persona)

    def preview(self, request: Request) -> Response:
        speaker = self.core.speaker
        if speaker is None:
            raise HttpError(503, "The voice engine isn't installed; run the installer again.")
        persona = self.core.personas.get(request.params["slug"])
        clip = persona.clip_path(self.core.home)
        text = request.query.get("text") or f"Hello, I'm {persona.name}."
        values = self.core.talk_values(persona)  # its own pace and loudness, as it would speak
        options: dict[str, Any] = {"voice": request.query.get("voice") or persona.voice.builtin,
                                   "recording": clip if clip and clip.exists() else None,
                                   "transcript": persona.voice.transcript}
        if "speed" in inspect.signature(speaker.preview).parameters:
            options["speed"] = self.core.speed_of(persona, values)
        audio = speaker.preview(self.core.pronounce(text[:300]), **options)
        if audio is None:
            raise HttpError(503, "The voice is still loading; try again in a moment.")
        return Response(200, traits.louder(audio, traits.gain(values)), "audio/wav")

    def design_voice(self, request: Request) -> dict[str, Any]:
        body = request.json()
        description = str(body.get("description") or "")
        if not description.strip() and body.get("accent"):  # the Customize panel's accent and voice
            persona = self.core.personas.get(request.params["slug"])
            description = traits.describe_voice(str(body.get("accent") or ""), str(body.get("gender") or ""),
                                                self.core.talk_values(persona))
        try:
            persona = self.core.personas.design_voice(request.params["slug"], description, self.core.designer)
        except ImportError:
            raise HttpError(503, "The voice designer needs mlx-audio; run the installer again.") from None
        except (RuntimeError, OSError) as exc:
            raise HttpError(502, f"The voice couldn't be designed: {exc}") from None
        if persona.slug == self.core.settings.persona:
            self.core.use_persona(persona.slug)
        return self.core.persona_view(persona)

    # Voice ID ---------------------------------------------------------------------------------------------------
    def voiceid(self, request: Request) -> dict[str, Any]:
        return self.core.voiceid.status()

    def voiceid_enroll(self, request: Request) -> dict[str, Any]:
        try:
            pcm = _pcm16(request.body)
            return self.core.voiceid.enroll(pcm)
        except VoiceIDError as exc:
            raise HttpError(400, str(exc)) from None
        except SpeechError as exc:
            raise HttpError(400, f"That recording couldn't be read ({exc}).") from None

    def voiceid_delete(self, request: Request) -> dict[str, Any]:
        self.core.voiceid.delete()
        return self.core.voiceid.status()

    # Plugins ----------------------------------------------------------------------------------------------------
    def plugins(self, request: Request) -> list[dict[str, Any]]:
        return self.core.plugins.catalog()

    def add_plugin(self, request: Request) -> dict[str, Any]:
        body = request.json()
        env = body.get("env") if isinstance(body.get("env"), dict) else {}
        self.core.plugins.add(str(body.get("name") or ""), str(body.get("command") or ""),
                              {str(k): str(v) for k, v in env.items()})
        self.core.plugins.refresh(str(body.get("name") or "").strip().lower())
        return {"ok": True}

    def plugin_action(self, request: Request) -> dict[str, Any]:
        name, action = request.params["name"], request.params["action"]
        plugins, body = self.core.plugins, request.json()
        if action == "enable":
            plugins.set_enabled(name, bool(body.get("enabled", True)))
        elif action == "trust":
            plugins.set_trusted(name, str(body.get("tool") or ""), bool(body.get("trusted", True)))
        elif action == "remove":
            plugins.remove(name)
        elif action == "check":
            plugins.refresh(name)
        else:
            raise HttpError(404, f"Plugins can't {action}.")
        return {"ok": True}

    # Devices ----------------------------------------------------------------------------------------------------
    def devices(self, request: Request) -> dict[str, Any]:
        try:
            hostname, problem = tailscale_hostname(), ""
        except RemoteError as exc:
            hostname, problem = "", str(exc)
        return {"remote_enabled": self.core.settings.remote.enabled, "tailscale": {"hostname": hostname,
                                                                                  "problem": problem},
                "address": f"https://{hostname}/remote" if hostname else "",
                "paired": [asdict(d) for d in self.core.devices.list()], "targets": self._targets()}


    def _targets(self) -> list[dict[str, Any]]:
        """The targets, with the workbench's desktop where Qwen's tunnel shows it (not the link setup saved)."""
        found = self.core.targets.list()
        for target in found:
            if target.get("kind") == "workbench" and self.core.settings.noca.workbench_vm:
                target["desktop_url"] = self.core.desktop.page()
        return found
    def pair(self, request: Request) -> dict[str, Any]:
        if not self.core.settings.remote.enabled:
            raise HttpError(409, "Turn on remote access first.")
        return {"code": self.core.devices.start_pairing(), "minutes": 10}

    def remove_device(self, request: Request) -> dict[str, Any]:
        return {"removed": self.core.devices.remove(request.params["name"])}

    def set_remote(self, request: Request) -> dict[str, Any]:
        enabled = bool(request.json().get("enabled"))
        tailscale = which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        done = run([tailscale, "serve", "--bg", str(self.core.settings.port)] if enabled else
                   [tailscale, "serve", "reset"], timeout=30)
        if enabled and not done.ok:
            raise HttpError(502, f"Tailscale Serve didn't start: {done.last_line()}")
        self.core.settings = settings_module.update(self.core.home, {"remote.enabled": enabled})
        return {"remote_enabled": enabled}

    def target_action(self, request: Request) -> dict[str, Any]:
        action = request.params["action"]
        if action == "start":
            self.core.targets.start(request.params["tid"])
        elif action == "stop":
            self.core.desktop.stop()
            self.core.targets.stop(request.params["tid"])
        elif action == "boot":  # the workbench running, and where it is: the app asks macOS to let it in there
            try:
                vm = self.core.targets.workbench(request.params["tid"])
                self.core.targets.boot(vm)
            except TargetError as exc:
                raise HttpError(503, str(exc)) from None
            return {"address": str(self.core.targets.vm_info(vm).get("address") or "")}
        elif action == "desktop":  # the workspace window's view: for the Mac app only, since it holds the password
            view_only = request.json().get("view_only", True) is not False
            try:
                return self.core.open_desktop(request.params["tid"], view_only=view_only)
            except (TargetError, DesktopError) as exc:
                raise HttpError(503, str(exc)) from None
        else:
            raise HttpError(404, f"Targets can't {action}.")
        return {"ok": True}

    def workspace(self, request: Request) -> dict[str, Any]:
        """The workspace window's trail (work/trail.py), with the project being built, if any."""
        listing = self.core.trail.listing()
        current = self.core.runner.current
        project = self.core.store.project(current) if current else None
        listing["project"] = project.title if project is not None else ""
        return listing

    # Rules and memory -------------------------------------------------------------------------------------------
    def rules(self, request: Request) -> dict[str, Any]:
        return {"rules": [asdict(rule) for rule in self.core.rules.list()], "facts": self.core.facts.list(),
                "style": self.core.grow.lines(self.core.persona().slug)}

    def reset_style(self, request: Request) -> dict[str, Any]:
        """What Grow learned for the persona in use, taken back (the Rules tab's Reset): its sliders are left alone."""
        self.core.grow.reset(self.core.persona().slug)
        self.core.apply_voice()
        return {"style": []}

    def add_rule(self, request: Request) -> dict[str, Any]:
        body = request.json()
        try:
            rule = self.core.rules.add(str(body.get("text") or ""), str(body.get("applies_to") or "everything"),
                                       source="app")
        except RuleError as exc:
            raise HttpError(400, str(exc)) from None
        return asdict(rule)

    def remove_rule(self, request: Request) -> dict[str, Any]:
        try:
            return asdict(self.core.rules.remove(request.params["rid"]))
        except RuleError as exc:
            raise HttpError(404, str(exc)) from None

    def forget(self, request: Request) -> dict[str, Any]:
        if not self.core.facts.forget(str(request.json().get("fact") or "")):
            raise HttpError(404, "Qwen doesn't remember that.")
        return {"ok": True}

    def speak(self, request: Request) -> dict[str, Any]:
        """Have the app say something now: ``qwenbot selftest`` checks the voice and the speakers with it."""
        text = " ".join(str(request.json().get("text") or "").split())[:300]
        if not text:
            raise HttpError(400, "Give the words to say.")
        if not self.core.streams:
            return {"queued": False, "why": "The app isn't connected to the core's audio stream."}
        return {"queued": True, "id": self.core.events.add("progress", text, speak=True).id}

    # Settings ---------------------------------------------------------------------------------------------------
    def get_settings(self, request: Request) -> dict[str, Any]:
        return {"settings": asdict(self.core.settings), "editable": sorted(EDITABLE)}

    def set_settings(self, request: Request) -> dict[str, Any]:
        changes = request.json().get("changes") or {}
        refused = sorted(set(changes) - EDITABLE)
        if refused:
            raise HttpError(400, f"These can't be changed from the app: {', '.join(refused)}.")
        old_phrase = self.core.settings.wake_phrase
        self.core.settings = settings_module.update(self.core.home, changes)
        self.core.reload_settings()
        return {"ok": True, "retrain_wake": self.core.settings.wake_phrase != old_phrase}


class RemoteRoutes:
    """A paired phone or PC: a page to talk (hold to speak, or type), see projects, and answer approvals."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def page(self, request: Request) -> Response:
        return Response(200, _asset("remote.html"), "text/html; charset=utf-8",
                        {"Content-Security-Policy": "default-src 'self'; media-src 'self' blob: data:; "
                                                    "connect-src 'self'; img-src 'self' data:"})

    def asset(self, request: Request) -> Response:
        name = request.params["asset"]
        kinds = {"remote.js": "text/javascript", "remote.css": "text/css"}
        if name not in kinds:
            raise HttpError(404, "There's nothing here.")
        return Response(200, _asset(name), kinds[name])

    def pair(self, request: Request) -> Response:
        body = request.json()
        key = self.core.devices.redeem(str(body.get("code") or ""), str(body.get("name") or "Phone"))
        return Response(200, b'{"ok": true}', headers={"Set-Cookie": device_cookie(key)})

    def status(self, request: Request) -> dict[str, Any]:
        return {"name": self.core.settings.name, "device": request.device,
                "projects": [_project(p) for p in self.core.store.projects(limit=8)],
                "approvals": [asdict(a) for a in self.core.gate.pending()]}

    def turn(self, request: Request) -> dict[str, Any]:
        kind = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind == "application/json":
            heard = str(request.json().get("text") or "").strip()
        else:
            if self.core.transcriber is None:
                raise HttpError(503, "Speech recognition isn't installed on the Mac; type instead.")
            heard = self.core.transcriber.transcribe(request.body, kind or "audio/webm")
        if not heard:
            return {"heard": "", "reply": "I didn't catch that.", "audio": ""}
        self.core.lifecycle.touch()
        reply = self.core.reply(heard, spoken=True, device=request.device)
        audio = self.core.voice(reply) if reply else None
        return {"heard": heard, "reply": reply, "audio": base64.b64encode(audio).decode() if audio else ""}

    def compare(self, request: Request) -> dict[str, Any]:
        body = request.json()
        coders = body.get("coders") or ["glimmer", "qwen4"]
        try:
            group = compare.start(self.core.runner, str(body.get("title") or "Comparison"),
                                  str(body.get("brief") or ""), [str(c) for c in coders],
                                  separate_available=self.core.settings.models.separate_coder)
        except compare.CompareError as exc:
            raise HttpError(400, str(exc)) from None
        return {"group": group}

    def compare_report(self, request: Request) -> dict[str, Any]:
        try:
            return compare.report(self.core.store, request.params["group"])
        except compare.CompareError as exc:
            raise HttpError(404, str(exc)) from None

    def decide(self, request: Request) -> dict[str, Any]:
        body = request.json()
        if not self.core.gate.decide(str(body.get("id") or ""), bool(body.get("approved")),
                                     by=f"device:{request.device}"):
            raise HttpError(409, "That was already decided.")
        return {"ok": True}


def _project(project: Any) -> dict[str, Any]:
    done, total = project.progress()
    return {"id": project.id, "title": project.title, "status": project.status, "phase": project.phase,
            "paused": project.paused, "done": done, "total": total, "question": project.question,
            "delivered_to": project.delivered_to, "updated": project.updated}


def _pcm16(data: bytes) -> bytes:
    """Any recording as 16 kHz mono 16-bit samples (ffmpeg converts what isn't already that WAV)."""
    import io
    import wave

    wav = data if data[:4] == b"RIFF" else to_wav16k(data)
    with wave.open(io.BytesIO(wav)) as clip:
        if clip.getframerate() != 16_000 or clip.getnchannels() != 1 or clip.getsampwidth() != 2:
            with wave.open(io.BytesIO(to_wav16k(data))) as converted:
                return converted.readframes(converted.getnframes())
        return clip.readframes(clip.getnframes())


def _asset(name: str) -> bytes:
    return resources.files("qwenbot.server").joinpath("web", name).read_bytes()
