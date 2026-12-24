"""``assistant jobs …`` (spec §7.8): the job applier's commands.

Every handler follows the core command's rules: a configuration problem is a ``ConfigError``, printed by
``assistant.cli.main`` with exit code 2, and changes are attributed to ``terminal`` in the action log.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from ...core.actionlog import format_records
from ...core.plugin import Reply
from ...core.power import held_awake, on_battery
from ...core.services import start
from ...core.settings import ConfigError, Home, load_settings
from ...core.yamledit import report_missing
from . import review_screen
from .browser import open_browser
from .config import Browser, JobsPaths, init_jobs
from .control import Pause
from .plugin import JobsPlugin

Out = Callable[[str], None]


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    jobs = commands.add_parser("jobs", help="The job applier.", description="The job applier.")
    sub = jobs.add_subparsers(dest="jobs_command", required=True)

    def add(name: str, handler: Callable[..., int], text: str) -> argparse.ArgumentParser:
        parser = sub.add_parser(name, help=text, description=text)
        parser.set_defaults(handler=handler)
        return parser

    add("init", _init, "Copy the example files into config/jobs/.")
    add("discover", _discover, "Look for new jobs and score them.")
    run = add("run", _run, "Search, then apply to the best matches.")
    run.add_argument("--limit", type=int, default=10)
    run.add_argument("--scheduled", action="store_true",
                     help="as the LaunchAgent runs it: skipped on battery (lifecycle.on_battery: wait), Mac kept awake")
    apply = add("apply", _apply, "Apply to one job by its link.")
    apply.add_argument("url")
    apply.add_argument("--force", action="store_true", help="apply even if you applied before")
    apply.add_argument("--watch", action="store_true", help="use the browser agent, which you watch and confirm")
    applied = add("applied", _applied, "Record applications you made elsewhere.")
    applied.add_argument("url", nargs="?")
    applied.add_argument("--csv", dest="csv_file", help="a CSV with company and title columns")
    applied.add_argument("--scan-email", action="store_true", help="record confirmations found in the inbox")
    evaluate = add("evaluate", _evaluate, "Compare a model with the current one for mapping and claim checks.")
    evaluate.add_argument("--model", required=True)
    evaluate.add_argument("--step", choices=["mapping", "claims", "both"], default="both")
    add("review", _review, "Open the review screen (on this Mac only).")
    add("login", _login, "Sign in to a job site in the applier's own browser.").add_argument("url")
    add("status", _status, "Show today's applications and the last few actions.")
    add("pause", _pause, "Pause applying (searching continues).").add_argument("--days", type=int, required=True)
    add("resume", _resume, "Resume applying.")


def _plugin(home: Home) -> JobsPlugin:
    services = start(home)
    plugin = next((p for p in services.plugins if isinstance(p, JobsPlugin)), None)
    if plugin is None:
        raise ConfigError(f"{home.assistant_yaml}: the jobs capability isn't loaded; add jobs to plugins:.")
    return plugin


def _print(reply: Reply, out: Out) -> None:
    out(reply.say)
    if reply.show.strip() and reply.show.strip() != reply.say.strip():
        out(reply.show)


def _init(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    paths = JobsPaths(home.root)
    created = init_jobs(paths)
    for path in created:
        out(f"Created {path}")
    if paths.settings not in created and paths.settings.exists():
        template = resources.files("assistant.plugins.jobs").joinpath("examples", "settings.yaml")
        report_missing(paths.settings, template.read_text(encoding="utf-8"), out)
    out("Next: fill in profile.yaml and master_resume.tex in config/jobs/, then run `assistant doctor`.")
    return 0


def _discover(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    _print(_plugin(home).find_jobs(), out)
    return 0


def _run(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    if not args.scheduled:
        _print(_plugin(home).run_once(limit=max(args.limit, 0)), out)
        return 0
    policy = load_settings(home).lifecycle
    if policy.enabled and policy.on_battery == "wait" and on_battery() is True:
        out("The Mac is on battery power, so this scheduled job run is skipped (lifecycle.on_battery: wait); the next "
            "one runs on power.")
        return 0
    with held_awake():
        _print(_plugin(home).run_once(limit=max(args.limit, 0)), out)
    return 0


def _apply(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    plugin = _plugin(home)
    if args.watch:
        reply = plugin.agent_apply(args.url, confirm=lambda question: ask(f"{question} [y/N] ").strip().lower()
                                   in ("y", "yes"))
    else:
        reply = plugin.apply_url(args.url, force=args.force)
    _print(reply, out)
    return 0


def _applied(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    plugin = _plugin(home)
    if args.scan_email:
        from datetime import datetime, timedelta

        from .config import load_jobs_settings

        days = load_jobs_settings(plugin.paths).sources.confirmation_lookback_days
        updates = plugin.scan_inbox(datetime.now().astimezone() - timedelta(days=days))
        out("\n".join(update.say() for update in updates) or "No new application emails.")
        return 0
    if args.csv_file:
        added, skipped = plugin.history.import_csv(Path(args.csv_file).expanduser().read_text(encoding="utf-8"))
        out(f"Recorded {added} application{'s' if added != 1 else ''}; {skipped} row{'s' if skipped != 1 else ''} "
            "skipped.")
        return 0
    if not args.url:
        out("Give a job link, or --csv FILE.")
        return 1
    match = plugin.find_link(args.url)
    if match is None:
        out("I couldn't identify that job. Say \"I applied to Globex's data engineer role\" instead.")
        return 1
    plugin.history.record(company=match["company"], title=match["title"], url=match["url"], adapter="elsewhere",
                          status="submitted")
    out(f"Recorded: {match['company']}, {match['title']}.")
    return 0


def _evaluate(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    from ...core.modelref import ModelStringError, candidates

    try:
        candidates(args.model)
    except ModelStringError as exc:
        raise ConfigError(f"--model: {exc}") from None
    out(_plugin(home).evaluate(args.model, step=args.step))
    return 0


def _review(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    import importlib.util
    import subprocess

    if importlib.util.find_spec("streamlit") is None:
        out("The review screen needs Streamlit: run `pip install streamlit`.")
        return 1
    out(f"The review screen is at {review_screen.URL} (Ctrl-C stops it).")
    return subprocess.run(review_screen.command(home.root), check=False).returncode


def _login(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    paths = JobsPaths(home.root)
    with open_browser(paths, Browser(headless=False, timeout_seconds=60)) as page:
        page.goto(args.url)
        out("Sign in, then close the browser window. The sign-in is kept for the applier's runs.")
        page.wait_for_event("close", timeout=0)
    return 0


def _status(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    plugin = _plugin(home)
    reply = plugin.actions()[0].run({})
    _print(reply if isinstance(reply, Reply) else Reply(str(reply)), out)
    recent = plugin.ctx.log.read(plugin="jobs")[-5:]
    if recent:
        out("Recent actions:")
        out(format_records(recent))
    return 0


def _pause(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    if args.days < 1:
        out("Pause for at least one day.")
        return 1
    until = Pause(JobsPaths(home.root).pause).pause(args.days)
    _plugin(home).ctx.log.record("jobs", "pause", days=args.days)
    out(f"Applying is paused until {until:%A, %B} {until.day}; searching continues.")
    return 0


def _resume(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    Pause(JobsPaths(home.root).pause).resume()
    _plugin(home).ctx.log.record("jobs", "resume")
    out("Applying is back on.")
    return 0
