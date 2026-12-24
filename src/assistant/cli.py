"""The ``assistant`` command (spec §7.8).

Every command handles a configuration problem by printing it and exiting with code 2, never with a traceback. The
global options are ``--home`` and ``-v``. Changes made here are attributed to ``terminal`` in the action log.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

from .core.actionlog import ActionLog, format_records
from .core.doctor import run_doctor
from .core.fsutil import PRIVATE
from .core.goals import GoalError, Goals
from .core.memory import Memory, NoteError
from .core.remote import RemoteError, tailscale_hostname
from .core.services import Services, start
from .core.settings import ASSISTANT_YAML, ConfigError, Home, init_home, load_settings, resolve_home, retired_settings
from .core.telemetry import Telemetry, format_report
from .core.yamledit import YamlEditError, report_missing, set_scalar

Out = Callable[[str], None]


def main(argv: Sequence[str] | None = None, *, out: Out = print, ask: Callable[[str], str] = input) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(message)s")
    home = resolve_home(args.home)
    try:
        return int(args.handler(home, args, out, ask) or 0)
    except (ConfigError, YamlEditError) as exc:
        print(f"Configuration problem: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assistant", description="A personal, local-first assistant.")
    parser.add_argument("--home", help="the home folder (default: $ASSISTANT_HOME, else ~/assistant-home)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show details while working")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, handler: Callable[..., int | None], text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(handler=handler)
        return sub

    command("init", _init, "Create the home folder and its starter files.").add_argument(
        "--launch-agents", action="store_true", help="also write the LaunchAgents to ~/Library/LaunchAgents")
    command("doctor", lambda home, args, out, ask: run_doctor(home, out=out), "Check that everything works.")
    voice = command("voice", _voice, "Open the voice window's server, or chat in Terminal.")
    mode = voice.add_mutually_exclusive_group(required=True)
    mode.add_argument("--serve", action="store_true", help="run the voice server (as the LaunchAgent does)")
    mode.add_argument("--text", action="store_true", help="the same conversation, typed in Terminal")
    command("brief", _brief, "Give the morning brief.").add_argument("--print", action="store_true",
                                                                       help="print it without delivering it")
    memory = command("memory", _memory, "List, add, forget, or edit memories.")
    memory.add_argument("action", nargs="?", default="list", choices=["list", "add", "forget", "edit"])
    memory.add_argument("text", nargs="*")
    memory.add_argument("--yes", action="store_true", help="forget without asking")
    log = command("log", _log, "Show the action log.")
    log.add_argument("--days", type=float)
    log.add_argument("--plugin")
    command("telemetry", _telemetry, "Turn telemetry on or off, or show its report.").add_argument(
        "action", choices=["on", "off", "report"])
    command("plugins", _plugins, "List the capabilities and any that failed to load.")
    command("migrate", _migrate, "Copy an old job-agent home into this one.").add_argument("old_home")
    command("remote", _remote, "Set up or show remote access.").add_argument("action", choices=["setup", "status"])
    devices = command("devices", _devices, "List, pair, add, or remove devices.")
    devices.add_argument("action", nargs="?", default="list", choices=["list", "pair", "add", "remove"])
    devices.add_argument("name", nargs="*")
    persona = command("persona", _persona, "List the personas, or check one (the active one by default).")
    persona.add_argument("action", nargs="?", default="list", choices=["list", "check"])
    persona.add_argument("name", nargs="?")
    goals = command("goals", _goals, "List, add, or close goals.")
    goals.add_argument("action", nargs="?", default="list", choices=["list", "add", "done", "drop"])
    goals.add_argument("text", nargs="*")
    goals.add_argument("--target", type=int)
    goals.add_argument("--metric")
    goals.add_argument("--due")
    command("watch", _watch, "Check every capability for news.").add_argument("--once", action="store_true")
    learn = command("learn", _learn, "Show, accept, or dismiss learning suggestions.")
    learn.add_argument("--accept", type=int)
    learn.add_argument("--dismiss", type=int)
    command("artifacts", _artifacts, "List the reports.")
    tasks = command("tasks", _tasks, "List Qwen's tasks; cancel, pause, resume, approve, or decline one; or "
                    "compare planner models on sample goals.")
    tasks.add_argument("action", nargs="?", default="list",
                       choices=["list", "cancel", "pause", "resume", "approve", "decline", "compare"])
    tasks.add_argument("number", nargs="?", type=int)
    tasks.add_argument("--model", action="append", help="for compare: a model to try (default: planner.model)")
    browser = command("browser", _browser, "Compare models on the browser's web tasks, on imitation sites on this "
                      "Mac (Q-WEB3), before making one the default.")
    browser.add_argument("action", choices=["compare"])
    browser.add_argument("--model", action="append", help="a model to try (default: browser.model, and "
                         "browser.claude when it's set)")
    browser.add_argument("--task", action="append", help="only this task (book, hours, contact, refuse, detour, "
                         "planted)")
    browser.add_argument("--show", action="store_true", help="show the browser window")
    schedules = command("schedules", _schedules, "List Qwen's schedules, or cancel or resume one.")
    schedules.add_argument("action", nargs="?", default="list", choices=["list", "cancel", "resume"])
    schedules.add_argument("number", nargs="?", type=int)
    command("talk", lambda home, args, out, ask: _talk(home, out),
            "Talk to Qwen from Terminal over the audio stream, as the Mac app will (use headphones).")
    command("location", _location, "Say where the Mac is, for the weather (a town, and its state or country)."
            ).add_argument("place", nargs="+", help='for example "Portland, OR"')
    command("status", _status, "Say whether Qwen is awake, working, dozing, or asleep, and what runs.")
    command("wake", _wake, "Wake Qwen, as the Wake button does.")
    command("sleep", _sleep, "Let Qwen doze now (the local model stops), or sleep fully with --full.").add_argument(
        "--full", action="store_true", help="unload speech too, as after thirty quiet minutes")
    try:
        from .plugins.jobs import cli as jobs_cli
    except ImportError as exc:
        logging.getLogger(__name__).debug("The jobs commands aren't available: %s", exc)
    else:
        jobs_cli.register(commands)
    try:
        from .plugins.errands import cli as errands_cli
    except ImportError as exc:
        logging.getLogger(__name__).debug("The errands commands aren't available: %s", exc)
    else:
        errands_cli.register(commands)
    from .voice import wakecli

    wakecli.register(commands)
    try:
        from .plugins.research import cli as research_cli
    except ImportError as exc:
        logging.getLogger(__name__).debug("The research commands aren't available: %s", exc)
    else:
        research_cli.register(commands)
    return parser


def _init(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .voice.persona import init_personas

    created = init_home(home)
    created += init_personas(home)
    Memory(home.memory_db, home.memory_md)
    for path in created:
        out(f"Created {path}")
    if not created:
        out(f"Everything was already in {home.root}; nothing was changed.")
    if home.assistant_yaml not in created and home.assistant_yaml.exists():
        report_missing(home.assistant_yaml, ASSISTANT_YAML, out)
        _report_retired(home, out)
    if args.launch_agents:
        from .core.launchd import (
            LaunchdError,
            app_agent_note,
            find_programs,
            retired_agents,
            stale_llama_agent,
            write_agents,
        )

        folder = Path.home() / "Library" / "LaunchAgents"
        try:
            settings = load_settings(home)
            local_model = settings.lifecycle.local_model if settings.lifecycle.enabled else "external"
            written = write_agents(find_programs(home.root), folder, learning=settings.learning.enabled,
                                   local_model=local_model)
        except LaunchdError as exc:
            out(str(exc))
            return 1
        out("Wrote these LaunchAgents (each checked to be a valid plist). Load them with:")
        for path in written:
            out(f"  launchctl bootstrap gui/$(id -u) {path}")
        for note in (stale_llama_agent(folder, local_model), retired_agents(folder), app_agent_note(folder)):
            if note:
                out(note)
        return 0
    out(f"Next: put your OpenAI key in {home.env}, then run `assistant doctor`.")
    return 0


def _voice(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .voice.app import serve, text_chat

    services = start(home)
    if args.serve:
        serve(services, say=out)
    else:
        text_chat(services, read=ask, write=out)
    return 0


def _brief(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .core import brief as brief_module

    services = start(home)
    made = brief_module.compose(plugins=services.plugins, goals=services.goals, metrics=services.metrics(),
                                artifacts=services.artifacts, state_path=home.brief, name=services.settings.user_name)
    if args.print:
        out(made.show)
        return 0
    where = brief_module.deliver(made, briefs=home.briefs, state_path=home.brief,
                                 push=lambda say, show: brief_module.push_to_window(home.voice, say, show),
                                 notify=lambda title, text: services.notifier.send(title, text))
    out("The brief was spoken in the open window." if where == "window" else
        "No window was open, so the brief went out as a notification.")
    return 0


def _memory(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    memory = Memory(home.memory_db, home.memory_md, log=ActionLog(home.actions))
    text = " ".join(args.text).strip()
    try:
        if args.action == "add":
            note = memory.add(text)
            out(f"Remembered ({note.id}): {note.text}")
        elif args.action == "forget":
            note = memory.get(int(text)) if text.isdigit() else memory.best_match(text)
            if note is None:
                out("No note matches that.")
                return 1
            if not args.yes and ask(f"Forget \"{note.text}\"? [y/N] ").strip().lower() not in ("y", "yes"):
                out("Kept it.")
                return 0
            memory.forget(note.id)
            out("Forgotten.")
        elif args.action == "edit":
            number, _, new_text = text.partition(" ")
            if not number.isdigit() or not new_text.strip():
                out("Usage: assistant memory edit ID NEW TEXT")
                return 1
            out(f"Changed: {memory.edit(int(number), new_text).text}")
        else:
            notes = memory.all()
            out("\n".join(f"{note.id}. {note.text}" for note in notes) if notes else "No memories yet.")
    except NoteError as exc:
        out(str(exc))
        return 1
    return 0


def _log(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    out(format_records(ActionLog(home.actions).read(days=args.days, plugin=args.plugin)))
    return 0


def _telemetry(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    settings = load_settings(home)
    if args.action == "report":
        out(format_report(Telemetry(home.telemetry, enabled=settings.telemetry.enabled).report()))
        return 0
    set_scalar(home.assistant_yaml, ["telemetry", "enabled"], args.action == "on")
    ActionLog(home.actions).record("core", "tracking", enabled=args.action == "on")
    out(f"Telemetry is {args.action}. The voice server picks it up when it restarts.")
    return 0


def _plugins(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    services = start(home)
    for plugin in services.plugins:
        out(f"{plugin.name}: {plugin.title}")
    for warning in services.warnings:
        out(f"Not loaded: {warning}")
    return 1 if services.warnings else 0


def _migrate(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    old = Path(args.old_home).expanduser()
    if not old.is_dir():
        raise ConfigError(f"{old} isn't a folder; give the old job-agent's home.")
    copied = 0
    for part in ("config", "data"):
        for source in sorted((old / part).rglob("*")) if (old / part).exists() else []:
            target = home.root / part / source.relative_to(old / part)
            if source.is_file() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                copied += 1
    if (old / ".env").exists() and not home.env.exists():
        shutil.copy2(old / ".env", home.env)
        home.env.chmod(PRIVATE)
        copied += 1
    out(f"Copied {copied} file{'s' if copied != 1 else ''}; files that already existed were left as they were.")
    return 0


def _remote(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    settings = load_settings(home)
    if args.action == "status":
        state = "on" if settings.remote.enabled else "off"
        out(f"Remote access is {state}{' at https://' + settings.remote.hostname if settings.remote.hostname else ''}.")
        logins = ", ".join(settings.remote.allowed_logins) or "any tailnet member with a device key"
        out(f"Allowed: {logins}.")
        return 0
    try:
        hostname = tailscale_hostname()
    except RemoteError as exc:
        out(str(exc))
        return 1
    set_scalar(home.assistant_yaml, ["remote", "hostname"], hostname)
    set_scalar(home.assistant_yaml, ["remote", "enabled"], True)
    ActionLog(home.actions).record("remote", "setup", hostname=hostname)
    out(f"Remote access is on for https://{hostname}/.")
    out(f"Next: run `tailscale serve --bg {settings.voice.port}`, then pair each device with `assistant devices pair`.")
    return 0


def _devices(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    services = start(home)
    name = " ".join(args.name).strip()
    try:
        if args.action == "pair":
            out(f"Pairing code: {services.devices.start_pairing()} (it works once, for 10 minutes).")
        elif args.action == "add":
            out(f"Key for {name} (shown only now): {services.devices.add(name)}")
        elif args.action == "remove":
            out(f"Removed {name}." if services.devices.remove(name) else f"There's no device called {name}.")
        else:
            devices = services.devices.list()
            out("\n".join(f"{d.name} ({d.kind}), last seen {d.last_seen or 'never'}" for d in devices) or "No devices.")
    except RemoteError as exc:
        out(str(exc))
        return 1
    return 0


def _goals(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    services = start(home)
    goals: Goals = services.goals
    text = " ".join(args.text).strip()
    try:
        if args.action == "add":
            goal = goals.add(text, metrics=services.metrics(), target=args.target, metric=args.metric, due=args.due)
            out(f"Goal {goal.id}: {goal.text}")
        elif args.action in ("done", "drop"):
            goal = goals.close(int(text), "done" if args.action == "done" else "dropped")
            out(f"Goal {goal.id} is {goal.status}.")
        else:
            out(goals.summary(services.metrics()) or "No goals yet.")
    except (GoalError, ValueError) as exc:
        out(str(exc))
        return 1
    return 0


def _watch(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .voice.app import watcher

    services: Services = start(home)
    watch = watcher(services)
    if args.once:
        found = watch.check()
        out(f"{len(found)} new event{'s' if len(found) != 1 else ''}.")
        return 0
    stopping = threading.Event()
    try:
        watch.run(services.settings.triggers.interval_minutes, stopping)
    except KeyboardInterrupt:
        stopping.set()
    return 0


def _learn(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    services = start(home)
    if services.learning is None:
        out("Learning is off. Turn it on with learning.enabled in assistant.yaml.")
        return 0
    reply = services.learning.decide("accept" if args.accept else "dismiss", args.accept or args.dismiss) \
        if (args.accept or args.dismiss) else services.learning.describe()
    out(reply.show or reply.say)
    return 0


def _artifacts(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    services = start(home)
    reply = services.artifacts.describe(limit=20)
    out(reply.show or reply.say)
    return 0


def _tasks(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .core.taskstore import TaskError, TaskStore

    if args.action == "compare":
        return _compare_planners(home, args, out)
    store = TaskStore(home.tasks_db)
    if args.action == "list":
        records = store.tasks()
        rows = [f"{record.id:>4}  {record.status:<9}  {record.progress:<16}  {record.title}" for record in records]
        out("\n".join(rows) or "There are no tasks yet.")
        return 0
    if args.number is None:
        out(f"Say which task, for example `assistant tasks {args.action} 3`.")
        return 1
    controls = {"cancel": store.cancel, "pause": store.pause, "resume": store.resume,
                "approve": lambda number: store.approve(number, True),
                "decline": lambda number: store.approve(number, False)}
    try:
        record = controls[args.action](args.number)
    except TaskError as exc:
        out(str(exc))
        return 1
    later = f"; it will be {args.action}d after the step it's on" if record.requested else ""
    out(f"Task {record.id} is {record.status}{later}.")
    return 0


def _talk(home: Home, out: Out) -> int:
    """The audio stream from Terminal (Q6b), until the Mac app does it (Q7)."""
    from .voice.talk import talk

    return talk(home.voice, out)


def _location(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    """Find the place by name and keep it (Q-LOC1): in assistant.yaml, and as the latest fix, which the Mac app's
    next report replaces."""
    from .core.location import LocationError, find_place, save_location

    try:
        place = find_place(" ".join(args.place))
    except LocationError as exc:
        out(str(exc))
        return 1
    save_location(home.assistant_yaml, place, home.location)
    out(f"The Mac is in {place.name} ({place.latitude:.2f}, {place.longitude:.2f}). Qwen uses it from now on; the Qwen "
        "app keeps it up to date itself when it may use your location.")
    return 0


def _schedules(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from datetime import datetime

    from .core.schedules import Schedules, describe, spoken
    from .core.taskstore import TaskStore

    schedules = Schedules(home.tasks_db, TaskStore(home.tasks_db))
    if args.action != "list":
        if args.number is None:
            out(f"Say which schedule, for example `assistant schedules {args.action} 2`.")
            return 1
        found = (schedules.cancel if args.action == "cancel" else schedules.resume)(args.number)
        if found is None:
            out(f"There's no schedule {args.number}.")
            return 1
        out(f"Schedule {found.id} is {'on' if found.enabled else 'off'}.")
        return 0
    rows = [f"{item.id:>4}  {'on ' if item.enabled else 'off'}  {item.title}: {describe(item.rule)}"
            + (f"; next {spoken(datetime.fromisoformat(item.next_run))}" if item.next_run and item.enabled else "")
            for item in schedules.schedules(everything=True)]
    out("\n".join(rows) or "Nothing is scheduled.")
    return 0


def _browser(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    """Run the browser's evaluation set with each model, on this Mac, and keep the report (Q-WEB3, Q-MOD3)."""
    from contextlib import contextmanager

    from .core import webeval
    from .core.modelref import candidates

    services = start(home)
    browser = services.settings.browser
    models = args.model or [*candidates(browser.model), *([browser.claude] if browser.claude else [])]
    tasks = [task for task in webeval.TASKS if not args.task or task.name in args.task]
    if not tasks:
        out(f"There's no task called {', '.join(args.task)}; the tasks are "
            f"{', '.join(task.name for task in webeval.TASKS)}.")
        return 1
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        out("The comparison needs Playwright: run `pip install -e .` and `playwright install chromium`.")
        return 1

    def claude() -> object:
        import anthropic  # type: ignore[import-not-found]

        return anthropic.Anthropic()

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(headless=not args.show)

        @contextmanager
        def open_page():  # type: ignore[no-untyped-def]
            context = chromium.new_context()
            try:
                yield context.new_page()
            finally:
                context.close()

        out(f"Running {len(tasks)} web tasks with {', '.join(models)}; this takes a few minutes per model.")
        outcomes = webeval.evaluate(models, llm=services.llm, open_page=open_page, claude=claude, tasks=tasks,
                                    say=out)
        chromium.close()
    out("")
    out(webeval.report(outcomes))
    saved = webeval.save(outcomes, home.data / "reports")
    out(f"\nKept as {saved}. Make a model the browser's default in assistant.yaml (browser: model:) once it passes "
        "the tasks you care about.")
    return 0


def _compare_planners(home: Home, args: argparse.Namespace, out: Out) -> int:
    """Plan the sample goals with each model, on this Mac: how long each took, and what it planned (Q-MOD3)."""
    import time

    from .core.modelref import candidates
    from .core.planner import SAMPLE_GOALS, make_plan
    from .voice.app import make_assistant

    services = start(home)
    offered = make_assistant(services, None).offered()
    if not offered:
        out("No capabilities are on, so there's nothing to plan with; turn some on in assistant.yaml (plugins).")
        return 1
    for model in args.model or list(candidates(services.settings.planner.model)):
        out(f"{model}:")
        for goal in SAMPLE_GOALS:
            began = time.monotonic()
            plan = make_plan(services.llm, model, goal, offered)
            steps = ", ".join(step.action for step in plan.steps) if plan else "no usable plan"
            out(f"  {time.monotonic() - began:6.1f} s  {goal[:56]:<56}  {steps}")
    return 0


def _status(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .core.lifecycle import NOT_RUNNING, RemoteLifecycle, ResourceError, describe

    try:
        snapshot = RemoteLifecycle(home.voice).snapshot()
    except ResourceError as exc:
        out(str(exc))
        return 1
    out(describe(snapshot) if snapshot is not None else NOT_RUNNING)
    return 0 if snapshot is not None else 1


def _wake(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    return _lifecycle_act(home, "wake", out)


def _sleep(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    return _lifecycle_act(home, "sleep" if args.full else "doze", out)


def _lifecycle_act(home: Home, action: str, out: Out) -> int:
    from .core.lifecycle import NOT_RUNNING, RemoteLifecycle, ResourceError, describe

    try:
        snapshot = RemoteLifecycle(home.voice).act(action)
    except ResourceError as exc:
        out(str(exc))
        return 1
    out(describe(snapshot).splitlines()[0] if snapshot is not None else NOT_RUNNING)
    return 0 if snapshot is not None else 1


def main_entry() -> None:
    """The console script: exit with ``main``'s status."""
    raise SystemExit(main())


def _persona(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from .voice.persona import list_personas, load_persona, persona_path

    voice = load_settings(home).voice
    names = [args.name or voice.persona] if args.action == "check" else list_personas(home)
    if not names:
        out("There are no personas yet; run `assistant init`.")
        return 1
    failed = False
    for slug in names:
        try:
            persona = load_persona(home, slug)
        except ConfigError as exc:
            out(f"✗ {slug}: {exc}")
            failed = True
            continue
        out(f"{'*' if slug == voice.persona else ' '} {slug}: {persona.speaking(voice.kokoro_voice)}")
        note = persona.needs_update(persona_path(home, slug))
        if note:
            out(f"    {note}")
            failed = failed or args.action == "check"
    return 1 if failed else 0


def _report_retired(home: Home, out: Out) -> None:
    """Name the settings and persona files an update retired, with what to change in each (decision 120)."""
    from .voice.persona import list_personas, load_persona, persona_path

    notes = [retired_settings(home)]
    for slug in list_personas(home):
        try:
            notes.append(load_persona(home, slug).needs_update(persona_path(home, slug)))
        except ConfigError:
            continue  # `assistant persona` and the doctor explain a persona that doesn't load
    for note in notes:
        if note:
            out(note)
