"""Starting the assistant's services from the home folder.

Why: the voice server, the Terminal chat, the brief, and every command need the same services, built the same way
from the same settings. ``start`` does that once.

Guarantees:
- ``.env`` is loaded first (never overriding the environment), then the settings, so a configuration problem is a
  ``ConfigError`` before anything starts.
- Capabilities are loaded by name (the built-ins by module path, others by entry point), so the core never imports
  one (NFR-8.1); one that fails to load becomes a warning (NFR-7.2).
- In every process but the voice server, the local model is asked for through the voice server's lifecycle
  (``RemoteLifecycle``) when the lifecycle runs it, so a command in Terminal starts it, and the voice server stops
  it again (decision 131).
- ``announce`` tells the owner something (FR-B5, FR-E1, Q-NOTE1): in the voice server, through its announcer, which
  says it in the open windows first and posts a notification only when nobody answers; in any other process, where
  no window can say it, as a notification at once. A failing window or channel never stops the caller.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .actionlog import ActionLog
from .announce import Announcement, notification
from .artifacts import Artifacts
from .autolearn import AutoLearner
from .claude_models import AnthropicMessages, ClaudeCodeCLI
from .contacts import Contacts
from .decisions import Decisions
from .gate import Approvals, Gatekeeper, Rules
from .goals import Goals
from .learning import Learning, LearningError
from .lifecycle import RemoteLifecycle
from .llm import LLM, Backend, LocalBackend
from .memory import Memory
from .notify import Notifier
from .ollama_models import OllamaChat
from .openai_models import CodexCLI, OpenAIResponses
from .plugin import EntryPointLike, Metric, Plugin, PluginContext, Reply, load_plugins
from .remote import Devices
from .schedules import Schedules
from .settings import CoreSettings, Home, load_dotenv, load_settings
from .tasks import TaskRunner
from .taskstore import TaskStore
from .telemetry import Telemetry

log = logging.getLogger(__name__)

BUILTIN_PLUGINS: dict[str, str | type[Plugin]] = {
    "jobs": "assistant.plugins.jobs.plugin:JobsPlugin",
    "research": "assistant.plugins.research.plugin:ResearchPlugin",
    "mail": "assistant.plugins.mail.plugin:MailPlugin",
    "messages": "assistant.plugins.messages.plugin:MessagesPlugin",
    "errands": "assistant.plugins.errands.plugin:ErrandsPlugin",
    "images": "assistant.plugins.images.plugin:ImagesPlugin",
    "weather": "assistant.plugins.weather.plugin:WeatherPlugin",
    "mcp": "assistant.plugins.mcp.plugin:MCPPlugin",
}


MAGNITUDE_URL = "http://127.0.0.1:10100/inference/v1"
GLIMMER_URL = "http://127.0.0.1:8081/v1"


def default_backends() -> dict[str, Backend]:
    return {
        "local": LocalBackend(), "openai": OpenAIResponses(), "codex": CodexCLI(), "ollama": OllamaChat(),
        "magnitude": LocalBackend(env_var="MAGNITUDE_URL", default_url=MAGNITUDE_URL, label="Magnitude"),
        "anthropic": AnthropicMessages(), "claude-code": ClaudeCodeCLI(),
        "glimmer": LocalBackend(env_var="GLIMMER_URL", default_url=GLIMMER_URL, label="Glimmer server"),
    }


@dataclass
class Services:
    home: Home
    settings: CoreSettings
    log: ActionLog
    telemetry: Telemetry
    llm: LLM
    memory: Memory | None
    goals: Goals
    artifacts: Artifacts
    devices: Devices
    notifier: Notifier
    tasks: TaskRunner
    plugins: list[Plugin] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    learning: Any = None
    gate: Any = None
    approvals: Any = None
    contacts: Any = None
    autolearn: Any = None
    lifecycle: Any = None
    taskstore: Any = None
    schedules: Any = None
    executor: Any = None
    announcer: Any = None

    def metrics(self) -> list[Metric]:
        found: list[Metric] = []
        for plugin in self.plugins:
            try:
                found.extend(plugin.metrics())
            except Exception:
                log.exception("The %s capability's metrics failed.", plugin.name)
        return found

    def announce(self, say: str, show: str = "", *, urgent: bool = False, kind: str = "info", brief: str = "",
                 target: str = "", settled: Callable[[], bool] | None = None) -> None:
        """Tell the owner something (see the module): ``kind`` is done, failed, approval, reminder, info, or notice."""
        note = Announcement(say, show, kind=kind, brief=brief, target=target, urgent=urgent, settled=settled)
        if self.announcer is not None:
            self.announcer.announce(note)
            return
        if note.kind == "notice":
            return
        host = self.settings.remote.hostname if self.settings.remote.enabled else ""
        sent = notification([note], name=self.settings.name, host=host)
        try:
            problems = self.notifier.send(sent.title, sent.message, link=sent.link, urgent=sent.urgent,
                                          actions=sent.actions, kind=sent.kind, target=sent.target)
        except Exception:
            log.exception("A notification couldn't be sent.")
            return
        for problem in problems:
            log.warning("Notification: %s", problem)


def start(
    home: Home,
    *,
    settings: CoreSettings | None = None,
    backends: Mapping[str, Backend] | None = None,
    builtin: Mapping[str, str | type[Plugin]] = BUILTIN_PLUGINS,
    entry_points: Callable[[], Iterable[EntryPointLike]] | None = None,
    notifier: Notifier | None = None,
    hindsight: Callable[[str], Any] | None = None,
) -> Services:
    load_dotenv(home)
    chosen = settings or load_settings(home)
    for folder in (home.data, home.logs, home.briefs, home.artifacts):
        folder.mkdir(parents=True, exist_ok=True)
    action_log = ActionLog(home.actions)
    telemetry = Telemetry(home.telemetry, enabled=chosen.telemetry.enabled)
    llm = LLM(backends if backends is not None else default_backends(), telemetry=telemetry)
    remote = RemoteLifecycle(home.voice)
    local, glimmer = llm.backend("local"), llm.backend("glimmer")
    if chosen.lifecycle.enabled and chosen.lifecycle.local_model == "managed" and isinstance(local, LocalBackend):
        local.ensure = lambda: remote.hold("local")
    if isinstance(glimmer, LocalBackend):
        glimmer.extra = {"chat_template_kwargs": {"reasoning_effort": chosen.planner.reasoning}}
        if chosen.lifecycle.enabled and chosen.planner.glimmer.strip():
            glimmer.ensure = lambda: remote.hold("planner")
    memory = Memory(home.memory_db, home.memory_md, log=action_log) if chosen.memory.enabled else None
    holder: list[Services] = []
    tasks = TaskRunner(max_parallel=chosen.tasks.max_parallel,
                       on_done=lambda name, reply: _task_done(holder[0], name, reply))
    services = Services(
        home=home, settings=chosen, log=action_log, telemetry=telemetry, llm=llm, memory=memory,
        goals=Goals(home.goals, log=action_log), artifacts=Artifacts(home.artifacts, log=action_log),
        devices=Devices(home.devices, home.pairing, log=action_log),
        notifier=notifier or Notifier(desktop=chosen.notify.desktop, ntfy_topic=chosen.notify.ntfy_topic),
        tasks=tasks,
    )
    holder.append(services)
    services.taskstore = TaskStore(home.tasks_db)
    services.schedules = Schedules(home.tasks_db, services.taskstore)
    if chosen.learning.enabled:
        options = {"memory": memory, "insights": home.insights, "every_days": chosen.learning.reflect_every_days}
        try:
            services.learning = (Learning(hindsight(chosen.learning.url), **options) if hindsight is not None
                                 else Learning.connect(chosen.learning.url, **options))
        except LearningError as exc:
            services.warnings.append(str(exc))
    services.gate = Gatekeeper(chosen.gate, home.gate, action_log)
    services.approvals = Approvals(lambda say, show, **more: services.announce(say, show, urgent=True, **more),
                                   timeout=chosen.gate.approval_minutes * 60)
    services.gate.rules = Rules(home.gate_rules)
    services.gate.approvals = services.approvals
    services.gate.announce = lambda say, show, **more: services.announce(say, show, **more)
    services.contacts = Contacts(home.contacts)
    if chosen.learning.automatic:
        services.autolearn = AutoLearner(llm=llm, memory=memory, log=action_log, state=home.autolearn,
                                         model=chosen.learning.automatic_model,
                                         per_day=chosen.learning.automatic_per_day)
    context = PluginContext(home=home.root, log=action_log, llm=llm, memory=memory, telemetry=telemetry,
                            announce=lambda say, show: services.announce(say, show),
                            decisions=Decisions(telemetry=telemetry), artifacts=services.artifacts,
                            learning=services.learning, gate=services.gate, approvals=services.approvals,
                            contacts=services.contacts)
    loaded = load_plugins(chosen.plugins, context, builtin=builtin, entry_points=entry_points)
    services.plugins = loaded.plugins
    services.warnings += loaded.warnings
    for warning in services.warnings:
        log.warning("%s", warning)
    return services


def _task_done(services: Services, name: str, reply: Reply) -> None:
    """A long action from the conversation finished (the runner has already filed it): done or failed (Q-NOTE1)."""
    _running, _waiting, finished = services.tasks.snapshot()
    failed = any(status.result is reply and status.state == "failed" for status in finished)
    brief = "" if failed else f"I finished {name}{'; the details are on screen' if reply.show else ''}."
    services.announce(reply.say, reply.show, kind="failed" if failed else "done", brief=brief)
