"""Running the voice window: the server, the event watcher, and the Terminal chat (FR-A8, FR-E1).

Guarantees:
- ``build`` connects the assistant, the speech engines given (none yet means the window offers typing), the devices,
  and the reports to one ``VoiceServer``, and gives it the announcer (Q-NOTE), through which every announcement in
  this process goes: said in the open windows first, a notification when nobody answers. ``serve`` runs its checks.
  It also gives the server the Mac app's API (``voice/appapi.py``, Q7), and the notifier the app's queue, so the app
  shows notifications itself while it's connected.
- The persona ``voice.persona`` names gives the brain its role and reply style, and the speech engine its voice, in
  the window and in Terminal alike (Q-PERS). One that can't be loaded is logged, and the assistant's name and
  ``voice.kokoro_voice`` stand in, so a broken persona file never silences the assistant.
- ``serve`` runs the lifecycle (Q-LIFE) unless ``lifecycle.enabled`` is false: the local model and speech start
  and stop with the state, tasks run inside its ``work``, and every model call holds the model it needs. It runs
  until Ctrl-C, SIGTERM (which launchd and the Mac app send), or the app asks for a restart (``/api/app/restart``),
  then stops the watcher, the server (which removes ``data/voice.json``), and the servers the lifecycle started;
  whatever runs it (the app, or launchd) starts it again.
- ``text_chat`` is the same conversation in Terminal, attributed to ``terminal`` in the action log.
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from ..core.announce import Announcer, QuietHours
from ..core.executor import Executor
from ..core.focus import FocusWatch
from ..core.fsutil import write_atomic, write_json
from ..core.lifecycle import EngineResource, Lifecycle, Resource
from ..core.llm import LocalBackend
from ..core.localmodel import managed, managed_glimmer
from ..core.notify import AppNotices, Notifier
from ..core.planner import make_plan
from ..core.plugin import Action, Reply
from ..core.power import PowerAssertion, on_battery
from ..core.schedules import Rule
from ..core.services import Services
from ..core.settings import ConfigError
from ..core.taskstore import Step
from ..core.triggers import Watcher
from . import speech, tts, wakeword
from .appapi import AppApi
from .assistant import REMIND, Assistant
from .engines import Speaker, Transcriber, WakeDetector
from .persona import Persona, load_persona
from .server import VoiceServer, VoiceSettings

log = logging.getLogger(__name__)


def build(
    services: Services,
    *,
    transcriber: Transcriber | None = None,
    speaker: Speaker | None = None,
    wake: WakeDetector | None = None,
    lifecycle: Lifecycle | None = None,
) -> VoiceServer:
    core = services.settings
    settings = VoiceSettings(
        name=core.name, port=core.voice.port, speak_replies=core.voice.speak_replies,
        speech_rate=core.voice.speech_rate, voice_name=core.voice.voice_name, follow_up=core.voice.follow_up,
        follow_up_seconds=core.voice.follow_up_seconds, barge_in=core.voice.barge_in,
        hands_free=core.voice.wake_phrase is not None and wake is not None,
        tailnet_host=core.remote.hostname if core.remote.enabled else "",
        allowed_logins=tuple(core.remote.allowed_logins),
    )
    server = VoiceServer(make_assistant(services, current_persona(services)), settings=settings,
                         devices=services.devices, artifacts=services.artifacts, state_path=services.home.voice,
                         transcriber=transcriber, speaker=speaker, wake=wake, lifecycle=lifecycle)
    server.announcer = services.announcer = make_announcer(services, server, lifecycle)
    notices = AppNotices()
    if isinstance(services.notifier, Notifier):
        services.notifier.app = notices
    server.app_api = AppApi(services, server, notices)
    return server


def make_announcer(services: Services, server: VoiceServer, lifecycle: Lifecycle | None) -> Announcer:
    """The announcer for this voice server (Q-NOTE1 to 4): its windows, the notifier, the owner's turns (from the
    lifecycle), the quiet hours, and, when ``announce.focus`` is on, the Mac's Focus."""
    settings = services.settings

    def feed(say: str, show: str, *, kind: str, speak: bool, target: str, listen: float) -> int:
        return server.push(say, show, kind=kind, speak=speak, target=target, listen=listen).id

    return Announcer(
        push=feed, notify=services.notifier.send, name=settings.name,
        host=settings.remote.hostname if settings.remote.enabled else "",
        listen_seconds=settings.announce.listen_seconds, quiet=QuietHours.parse(settings.announce.quiet_hours),
        focus=FocusWatch() if settings.announce.focus else None,
        talking=lifecycle.talking if lifecycle is not None else (lambda: False),
        conversing=(lambda: lifecycle.state == "awake") if lifecycle is not None else (lambda: False),
    )


def make_assistant(services: Services, persona: Persona | None) -> Assistant:
    """The assistant, speaking as ``persona`` (its role and reply style), or as itself when there's none."""
    if persona is None:
        return Assistant(services)
    return Assistant(services, role=persona.settings.role_prompt, style=persona.settings.reply_style)


def make_lifecycle(services: Services, transcriber: Any = None, speaker: Any = None, *,
                   local: Resource | None = None, power: Resource | None = None, glimmer: Resource | None = None,
                   battery: Callable[[], bool | None] = on_battery) -> Lifecycle:
    """This voice server's lifecycle, hooked into the model layer and the task queue (Q-LIFE1 to 4)."""
    settings = services.settings.lifecycle
    resources: dict[str, Resource] = {}
    for name, engine in (("speech", transcriber), ("voice", speaker)):
        if engine is not None and hasattr(engine, "unload"):
            resources[name] = EngineResource(name, engine)
    if settings.local_model == "managed":
        server = local or managed(services.home.logs, services.home.llama_pid)
        if server is not None:
            resources["local"] = server
    source = services.settings.planner.glimmer.strip()
    planner = glimmer or (managed_glimmer(source, services.home.logs, services.home.glimmer_pid) if source else None)
    if planner is not None:
        resources["planner"] = planner
    lifecycle = Lifecycle(resources=resources, power=power or PowerAssertion(),
                          doze_after=settings.doze_after_minutes * 60, sleep_after=settings.sleep_after_minutes * 60,
                          on_battery=settings.on_battery, battery=battery, journal=services.home.lifecycle)
    services.lifecycle = lifecycle
    backend = services.llm.backend("local")
    if isinstance(backend, LocalBackend):
        backend.ensure = (lambda: lifecycle.hold("local")) if "local" in resources else None
    planning = services.llm.backend("glimmer")
    if isinstance(planning, LocalBackend):
        planning.ensure = (lambda: lifecycle.hold("planner")) if "planner" in resources else None
    services.tasks.around = lambda name: lifecycle.work(name)
    return lifecycle


BRIEF = "qwen.morning_brief"


def make_executor(services: Services, assistant: Assistant) -> Executor:
    """The task queue's executor: plans with ``planner.model``, runs steps with the conversation's actions and Qwen's
    own (the morning brief, and saying a reminder, announced as one), queues what the schedules make due, and holds
    work asked for in a conversation until the conversation is over (Q-CONV3)."""
    lifecycle = services.lifecycle
    own = {BRIEF: Action("morning_brief", "Give the morning brief",
                         run=lambda _slots: deliver_brief(services, assistant)),
           REMIND: Action("remind", "Say a reminder", slots=("text",), run=say_reminder)}
    ensure_builtins(services, assistant)
    return Executor(services.taskstore, lambda: {**assistant.registry(), **own},
                    planner=lambda goal: make_plan(services.llm, services.settings.planner.model, goal,
                                                   assistant.offered()),
                    announce=lambda say, show, **more: services.announce(say, show, **more),
                    kinds={REMIND: "reminder"},
                    around=(lambda title: lifecycle.work(title)) if lifecycle is not None else None,
                    max_parallel=services.settings.tasks.max_parallel,
                    talking=(lambda: lifecycle.state == "awake") if lifecycle is not None else (lambda: False),
                    schedule=services.schedules.tick if services.schedules is not None else None)


def ensure_builtins(services: Services, assistant: Assistant) -> None:
    """The job runs and the morning brief as Qwen's own schedules (decision 143), made once, at the times their
    LaunchAgents used; cancelled, they stay cancelled."""
    if services.schedules is None:
        return
    if "jobs.apply" in assistant.registry():
        services.schedules.ensure_builtin("jobs", "the job run", Rule("daily", ((10, 0), (14, 0), (18, 0))),
                                          "every day at 10 AM, 2 PM, and 6 PM", [Step("jobs.apply", {"count": "10"})])
    services.schedules.ensure_builtin("brief", "the morning brief", Rule("daily", ((8, 30),)), "every day at 8:30 AM",
                                      [Step(BRIEF)])


def say_reminder(slots: Mapping[str, str]) -> Reply:
    """A reminder's one step: what the owner asked to be reminded of, in their words (Q-NOTE1)."""
    text = " ".join(str(slots.get("text") or "").split()).rstrip(" .!")
    return Reply(f"Reminder: {text}." if text else "Reminder: you asked me to remind you about now.")


def deliver_brief(services: Services, assistant: Assistant) -> Reply:
    """The morning brief, saved in ``briefs`` as the brief command saves it; the queue then announces it."""
    reply = assistant.compose_brief()
    now = datetime.now().astimezone()
    write_atomic(services.home.briefs / f"{now.date().isoformat()}.md", reply.show)
    write_json(services.home.brief, {"delivered": now.isoformat(timespec="seconds"), "date": now.date().isoformat()})
    return reply


def current_persona(services: Services) -> Persona | None:
    """The persona ``voice.persona`` names, or ``None`` (logged) when it can't be loaded."""
    try:
        return load_persona(services.home, services.settings.voice.persona)
    except ConfigError as exc:
        log.warning("%s", exc)
        return None


def watcher(services: Services) -> Watcher:
    sources = [(plugin.name, plugin.watch) for plugin in services.plugins]
    if services.learning is not None:
        sources.append(("learning", services.learning.watch))
    if services.autolearn is not None:
        sources.append(("autolearn", services.autolearn.watch))
    return Watcher(sources, services.home.watch,
                   deliver=lambda _source, event: services.announce(event.say, event.show, urgent=True))


def engines(services: Services) -> tuple[Transcriber | None, Speaker | None, WakeDetector | None]:
    """The speech engines the settings ask for and that are installed, loading in the background (NFR-4.4)."""
    voice = services.settings.voice
    persona = current_persona(services)
    transcriber = speech.choose(voice.speech_engine, parakeet_model=voice.parakeet_model,
                                whisper_model=voice.speech_model)
    speaker = tts.choose(voice.tts, model_name=voice.kokoro_model,
                         voice=persona.voice(voice.kokoro_voice) if persona else voice.kokoro_voice,
                         speed=voice.speech_rate, cloning_model=voice.cloning_model) if voice.speak_replies else None
    if speaker is not None and persona is not None:
        speaker.use(voice=persona.voice(voice.kokoro_voice), recording=persona.recording,
                    transcript=persona.settings.voice.transcript)
    wake = wakeword.choose(voice.wake_phrase, threshold=voice.wake_threshold, home=services.home)
    for engine in (transcriber, speaker, wake):
        if engine is not None:
            engine.start()
    return transcriber, speaker, wake


def serve(services: Services, *, stop: threading.Event | None = None, say: Callable[[str], None] = print) -> None:
    transcriber, speaker, wake = engines(services)
    lifecycle = make_lifecycle(services, transcriber, speaker) if services.settings.lifecycle.enabled else None
    server = build(services, transcriber=transcriber, speaker=speaker, wake=wake, lifecycle=lifecycle)
    stopping = stop or threading.Event()
    server.request_stop = stopping.set
    server.start()
    if lifecycle is not None:
        threading.Thread(target=lifecycle.run, args=(stopping,), name="lifecycle", daemon=True).start()
    services.executor = make_executor(services, server.conversation)
    threading.Thread(target=services.executor.run, args=(stopping,), name="executor", daemon=True).start()
    if server.announcer is not None:
        threading.Thread(target=server.announcer.run, args=(stopping,), name="announcer", daemon=True).start()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_args: stopping.set())
    if services.settings.triggers.enabled:
        threading.Thread(target=watcher(services).run, args=(services.settings.triggers.interval_minutes, stopping),
                         name="watcher", daemon=True).start()
    say(f"{services.settings.name} is listening at http://127.0.0.1:{server.port}/ (Ctrl-C stops it).")
    try:
        stopping.wait()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        server.stop()
        if lifecycle is not None:
            lifecycle.close()


def text_chat(services: Services, *, read: Callable[[str], str] = input, write: Callable[[str], None] = print) -> None:
    assistant = make_assistant(services, current_persona(services))
    write(f"{services.settings.name} is ready. Type a request, or an empty line to stop.")
    while True:
        try:
            line = read("> ")
        except EOFError:
            break
        if not line.strip():
            break
        for reply in assistant.handle(line):
            write(reply.say)
            if reply.show.strip() and reply.show.strip() != reply.say.strip():
                write(reply.show)
