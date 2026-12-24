"""The core process (``qwenbot serve``, which the Mac app runs as its child): every service, wired together.

    voice in/out (the app's audio stream) -> brain (Qwen4) -> tools: projects, approvals, personas, plugins
    runner -> orchestrator (Glimmer) -> coder (Cascade-3) -> workspace -> NOCA Lite -> workbench VM
    every model call -> the gateway -> the scheduler -> one llama-server per core

It also answers the audio stream's hooks (voice/stream.py, from the old project): ``transcriber``,
``converse_stream``, ``voice``, ``seconds_of``, ``lifecycle``, ``events``, and ``announcer``.
"""

from __future__ import annotations

import io
import logging
import threading
import time
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .. import power, settings as settings_module
from ..agents import research
from ..agents.brain import Brain
from ..agents.orchestrator import Orchestrator
from ..agents.workspace import LiteTransport, Workspace
from ..devices import Devices, key_from_authorization, key_from_cookie, login_allowed
from ..home import Home
from ..lifecycle import Lifecycle
from ..models import catalog
from ..models.client import ModelClient
from ..models.gateway import Gateway
from ..models.memory import Observed
from ..models.scheduler import Scheduler, run_housekeeping
from ..models.server import LlamaServer
from ..noca.cli import Noca
from ..noca.targets import Targets
from ..personas import PersonaError, Personas
from ..plugins.registry import Plugins
from ..work.events import EventFeed
from ..work.gate import Gate
from ..work.runner import Runner
from ..work.store import Project, Store

log = logging.getLogger(__name__)


class Remote:
    """What http.Server asks about paired devices."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def enabled(self) -> bool:
        return self.core.settings.remote.enabled

    def login_allowed(self, header: str | None) -> bool:
        return login_allowed(header, self.core.settings.remote.allowed_logins)

    def device(self, cookie: str | None, authorization: str | None) -> str | None:
        found = self.core.devices.check(key_from_cookie(cookie) or key_from_authorization(authorization))
        return found.name if found else None


class Core:
    def __init__(self, home: Home | None = None, *, client: Any = None, servers: dict[str, Any] | None = None,
                 noca: Noca | None = None, transcriber: Any = "auto", speaker: Any = "auto") -> None:
        self.home = (home or Home()).ensure()
        self.settings = settings_module.load(self.home)
        if not self.home.settings_file.exists():
            settings_module.save(self.home, self.settings)
        self.stop_event = threading.Event()
        specs = catalog.specs(self.settings, self.home)
        self.specs = specs
        self.servers = servers or {role: LlamaServer(spec, self.home.logs, self.home.data / f"{role}.pid")
                                   for role, spec in specs.items()}
        self.scheduler = Scheduler(specs, self.servers, budget_gb=self.settings.models.budget_gb,
                                   observed=Observed(self.home.observed))
        self.gateway = Gateway(self.scheduler, specs, port=self.settings.models.gateway_port)
        self.client = client or ModelClient(self.gateway.url)
        self.store = Store(self.home.db)
        self.events = EventFeed()
        self.announcer = self.events
        self.gate = Gate(self.store, self.events, lambda: self.settings.noca.mac_approval)
        self.noca = noca or Noca()
        self.targets = Targets(lambda: self.settings, self.home.noca_state)
        work = self.settings.work
        self.orchestrator = Orchestrator(self.client, self.store, self.gate, self.events,
                                         max_milestones=work.max_milestones, review_rounds=work.review_rounds,
                                         coder_turns=work.coder_turns, command_timeout=work.command_timeout,
                                         search=self._search, deliver=self._deliver)
        self.runner = Runner(self.store, self.events, self.orchestrator, self.workspace_for,
                             on_battery=lambda: bool(power.on_battery()),
                             work_on_battery=lambda: self.settings.lifecycle.work_on_battery,
                             power=power.PowerAssertion(), gate=self.gate, mac_workspace_for=self.mac_workspace_for)
        self.personas = Personas(self.home)
        self.personas.seed()
        self.plugins = Plugins(self.home.mcp_file, self.home.logs, core_status=self.core_plugins)
        self.devices = Devices(self.home.devices, self.home.pairing)
        self.remote = Remote(self)
        self.lifecycle = Lifecycle(lambda: self.settings)
        self.brain = Brain(self.client, store=self.store, runner=self.runner, gate=self.gate,
                           personas=self.personas, settings=lambda: self.settings, persona_changed=self.use_persona,
                           devices=self.devices_text, plugins=self.plugins, memory_file=self.home.memory_file,
                           brain_ready=lambda: self.scheduler.status()["roles"]["brain"]["state"] == "loaded")
        self.transcriber = self._transcriber() if transcriber == "auto" else transcriber
        self.speaker = self._speaker() if speaker == "auto" else speaker
        self.streams = 0
        self._speaking_until = 0.0
        self.lifecycle.on_change(self._presence_changed)
        self.use_persona(self.settings.persona, save=False)

    # Running ----------------------------------------------------------------------------------------------------
    def start(self) -> None:
        self.gateway.start()
        self.runner.start()
        self.lifecycle.run(self.stop_event)
        run_housekeeping(self.scheduler, self.stop_event)
        for engine in (self.transcriber, self.speaker):
            if engine is not None:
                engine.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.runner.shutdown()
        self.gateway.stop()
        self.plugins.close()
        self.scheduler.unload_all()

    def reload_settings(self) -> None:
        self.settings = settings_module.load(self.home)
        self.scheduler.budget_gb = self.settings.models.budget_gb

    # The audio stream's hooks -----------------------------------------------------------------------------------
    def converse_stream(self, text: str, *, spoken: bool = True, device: str | None = None,
                        recognized_ms: float | None = None, cancel: threading.Event | None = None
                        ) -> Iterator[dict[str, Any]]:
        self.lifecycle.touch()
        yield from self.brain.converse_stream(text, spoken=spoken, device=device, recognized_ms=recognized_ms,
                                              cancel=cancel)
        self.lifecycle.touch()

    def voice(self, sentence: str) -> bytes | None:
        if self.speaker is None:
            return None
        try:
            audio = self.speaker.wav(sentence)
        except Exception:
            log.exception("Speaking a sentence failed")
            return None
        if audio:
            now = time.monotonic()
            self._speaking_until = max(self._speaking_until, now) + self.seconds_of(audio)
        return audio

    def speaking(self) -> bool:
        """Whether Qwen's voice is (about to be) playing: the wake listener ignores the phrase meanwhile."""
        return time.monotonic() < self._speaking_until + 0.5

    @staticmethod
    def seconds_of(audio: bytes) -> float:
        try:
            with wave.open(io.BytesIO(audio)) as clip:
                return clip.getnframes() / float(clip.getframerate() or 1)
        except (wave.Error, EOFError):
            return 1.0

    def app_stream(self, change: int) -> None:
        self.streams = max(0, self.streams + change)

    # Personas ---------------------------------------------------------------------------------------------------
    def use_persona(self, slug: str, *, save: bool = True) -> None:
        try:
            persona = self.personas.get(slug)
        except PersonaError:
            persona = self.personas.list()[0]
        if self.speaker is not None:
            clip = persona.clip_path(self.home)
            self.speaker.use(voice=persona.voice.builtin, recording=clip if clip and clip.exists() else None,
                             transcript=persona.voice.transcript)
        if save and persona.slug != self.settings.persona:
            self.settings = settings_module.update(self.home, {"persona": persona.slug})

    # Workspaces -------------------------------------------------------------------------------------------------
    def workspace_for(self, project: Project) -> Workspace:
        transport = LiteTransport(self.noca, self.settings.noca.workbench_sandbox)
        return Workspace(transport, f"{self.vm_home(transport)}/qwen/{project.slug}",
                         command_timeout=self.settings.work.command_timeout)

    def mac_workspace_for(self, project: Project) -> Workspace:
        if not project.delivered_to:
            raise RuntimeError(f"{project.title} isn't on the Mac yet.")
        return Workspace(LiteTransport(self.noca, self.settings.noca.mac_sandbox), project.delivered_to,
                         command_timeout=self.settings.work.command_timeout)

    def vm_home(self, transport: LiteTransport) -> str:
        known = self.targets.state.get("vm_home")
        if known:
            return str(known)
        code, output = Workspace(transport, "/").run('printf %s "$HOME"', timeout=30)
        home = output.strip() if code == 0 and output.strip().startswith("/") else "/home/ubuntu"
        self.targets.remember(vm_home=home)
        return home

    def _deliver(self, project: Project) -> str:
        transport = LiteTransport(self.noca, self.settings.noca.workbench_sandbox)
        source = f"{self.vm_home(transport)}/qwen/{project.slug}"
        where = self.targets.deliver(self.settings.noca.workbench_vm, source,
                                     Path(self.settings.work.deliver_to).expanduser(), project.slug)
        return str(where)

    def _search(self, query: str) -> str:
        try:
            results = research.search(self.settings.searxng_url, query, limit=5)
        except research.SearchError as exc:
            return f"Search isn't available: {exc}"
        pages = research.read_pages(results[:2], chars=4000)
        lines = [f"- {r.title} ({r.url}): {r.snippet}" for r in results]
        lines += [f"\n## {p.title} ({p.url})\n{p.text}" for p in pages]
        return "\n".join(lines) or "No results."

    # What the tabs show -----------------------------------------------------------------------------------------
    def core_plugins(self) -> list[dict[str, Any]]:
        roles = self.scheduler.status()["roles"]
        listed = [{"name": info["title"], "enabled": True, "problem": info["problem"],
                   "detail": f"{info['state']}, about {info['size_gb']:g} GB"} for info in roles.values()]
        listed.append({"name": "Workbench (NOCA)", "enabled": bool(self.settings.noca.workbench_vm), "problem": "",
                       "detail": "isolated VM where projects are built"})
        listed.append({"name": "Web search (SearXNG)", "enabled": True, "problem": "",
                       "detail": self.settings.searxng_url})
        cloning = self.speaker is not None and getattr(self.speaker, "cloner", None) is not None
        listed.append({"name": "Voice cloning", "enabled": cloning, "problem": "",
                       "detail": self.settings.voice.cloning_model or "off"})
        return listed

    def devices_text(self) -> str:
        paired = ", ".join(device.name for device in self.devices.list()) or "none"
        machines = "; ".join(f"{t['name']}: {t['state']}" for t in self.targets.list())
        return f"Paired devices: {paired}. Machines Qwen works on: {machines}."

    # Inside -----------------------------------------------------------------------------------------------------
    def _presence_changed(self, state: str) -> None:
        self.scheduler.set_presence(state)
        if state == "awake":
            for engine in (self.transcriber, self.speaker):
                if engine is not None:
                    engine.start()
        elif state == "asleep":
            self.brain.forget_conversation()
            for engine in (self.transcriber, self.speaker):
                if engine is not None:
                    engine.unload()

    def _transcriber(self) -> Any:
        from ..voice import speech

        voice = self.settings.voice
        return speech.choose(voice.stt, parakeet_model=voice.parakeet_model, whisper_model=voice.whisper_model)

    def _speaker(self) -> Any:
        from ..voice import tts

        voice = self.settings.voice
        return tts.choose(voice.tts, model_name=voice.kokoro_model, voice="af_heart", speed=voice.speech_rate,
                          cloning_model=voice.cloning_model)
