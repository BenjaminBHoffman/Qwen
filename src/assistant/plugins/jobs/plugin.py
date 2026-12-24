"""The job applier capability: its actions, state, brief, metrics, models, and checks (FR-G, FR-B1).

Guarantees:
- Instant phrasings cover the common requests: status, find jobs, the best matches, pause for N days, resume, and "I
  applied to Globex's data engineer role". Finding jobs runs as a background task, and pausing waits for a yes.
- ``state()`` gives the brain counts and names only, never personal values.
- A setup problem (a missing profile, a broken settings file) is reported as a plain reply, never raised into the
  conversation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ...core.actionlog import Record
from ...core.fsutil import read_json, write_json
from ...core.llm import PlanLimitReached
from ...core.memory import Memory, tokens
from ...core.plugin import (
    Action,
    BriefSection,
    Check,
    Confirm,
    Event,
    Metric,
    Plugin,
    PluginContext,
    Reply,
    Result,
    Task,
    number,
)
from ...core.settings import ConfigError, Home, load_settings
from . import codes, inbox, leads, review_screen
from . import discovery as discovery_module
from .accounts import Accounts, AccountsError
from .actions import AnsweringDialog
from .browser import open_browser
from .config import JobsPaths, JobsSettings, contact, load_jobs_settings, load_profile
from .control import AlreadyRunning, Pause, last_run, save_last_run
from .forms import AnswerBank, LabelCache, flatten
from .history import History, normalize_url
from .latex_tailor import PrivacyError, compile_tex, hide_contacts
from .matching import filter_jobs, preferences, rank, write_digest
from .pipeline import ADAPTERS, Runner, summarize
from .review import Review
from .review_queue import ReviewQueue

log = logging.getLogger(__name__)


class JobsPlugin(Plugin):
    name = "jobs"
    title = "Jobs"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self.paths = JobsPaths(ctx.home)
        self.history = History(self.paths.agent_db, log=ctx.log)
        self.pause_state = Pause(self.paths.pause)
        self.fetch = discovery_module.get_json
        self.open_page = lambda settings: open_browser(self.paths, settings.browser)
        self.compile_fn = compile_tex
        self.adapters = ADAPTERS
        self.clock = lambda: datetime.now().astimezone()
        self.open_review = review_screen.open_screen
        self.accounts = Accounts()
        self.code_sources = self._code_sources
        self.read_inbox = codes.imap_messages
        ctx.log.add_listener(self._experience)

    def actions(self) -> list[Action]:
        return [
            Action("status", "Say how the job search is going", lookup=True, run=self._status,
                   quick=(r"(?:job )?(?:search )?status", r"how(?:'s| is) the job search(?: going)?")),
            Action("find", "Look for new jobs", run=self._find,
                   quick=(r"(?:find|look for|search for) (?:new |some )?jobs?", r"any new jobs")),
            Action("matches", "List the best new matches", lookup=True, run=self._matches,
                   quick=(r"(?:show|list) (?:me )?(?:the |my )?(?:best |top )?(?:job )?matches",)),
            Action("pause", "Pause applying for some days", slots=("days",), run=self._pause,
                   quick=(r"pause (?:applying|applications|the job search)(?: for)? (?P<days>[\w-]+(?: \w+)?) days?",)),
            Action("resume", "Resume applying", run=self._resume,
                   quick=(r"resume (?:applying|applications|the job search)", r"start applying again")),
            Action("apply", "Apply to the best new jobs", slots=("count",), run=self._apply,
                   quick=(r"apply now", r"apply to (?:the |my )?(?:best |top |new )*jobs",
                          r"apply to (?P<count>[\w-]+) (?:new |more |of the )?jobs?")),
            Action("apply_job", "Apply to one job by name", slots=("job",), run=self._apply_job,
                   quick=(r"apply to the (?P<job>.+?) (?:job|role|position)",)),
            Action("queue", "List the applications waiting for review", lookup=True, run=self._queue,
                   quick=(r"(?:what'?s in |show |list )?(?:the |my )?(?:review )?queue",
                          r"what'?s waiting for (?:me|review)")),
            Action("answer", "Answer the questions applications are waiting on", run=self._answer,
                   quick=(r"(?:let'?s )?answer (?:the |my |some )?(?:queued )?questions", r"answer the queue")),
            Action("review", "Open the review screen", run=self._review,
                   quick=(r"open (?:the )?review(?: screen)?", r"show (?:me )?the review screen")),
            Action("applied", "Record a job I applied to myself", slots=("company", "title"), run=self._applied,
                   quick=(r"i applied to (?P<company>.+?)'s (?P<title>.+?)(?: role| job| position)?",)),
        ]

    def state(self) -> str:
        paused = self.pause_state.paused_until()
        parts = [f"{self.history.submitted_today(auto_only=False)} applications submitted today"]
        matches = read_json(self.paths.latest_matches, [])
        if matches:
            parts.append(f"{len(matches)} current matches")
        if paused:
            parts.append(f"applying paused until {paused:%b} {paused.day}")
        return "; ".join(parts)

    def brief(self, since: datetime) -> BriefSection | None:
        matches = read_json(self.paths.latest_matches, [])
        events = self.history.events(since)
        interviews = [event for event in events if event.kind == "interview"]
        if not matches and not events:
            return None
        spoken = []
        if interviews:
            spoken.append(f"{len(interviews)} interview request{'s' if len(interviews) != 1 else ''} came in.")
        if matches:
            best = matches[0]
            spoken.append(f"Your best match is {best['company']}'s {best['title']}, at fit {best['score']}.")
        lines = [f"- **{m['company']}**, [{m['title']}]({m['url']}), fit {m['score']}" for m in matches[:5]]
        lines += [f"- {event.kind.capitalize()}: {event.company}, {event.title}" for event in events]
        return BriefSection("Jobs", " ".join(spoken), "\n".join(lines))

    def _experience(self, record: Record) -> None:
        """Turn an outcome in the action log into an experience in Hindsight's jobs bank (FR-C5): what happened,
        to which company and role, with the fit score and how it was sent. Never answers or personal data."""
        learning = self.ctx.learning
        if learning is None or record.plugin != "jobs":
            return
        key = str(record.details.get("job", ""))
        if record.action == "review.save":
            text = f"Answered {record.details.get('fields', 0)} application questions for {key}."
        elif record.action == "status":
            application = self.history.get(key)
            status = str(record.details.get("status", ""))
            if application is None or status in ("queued", "retry"):
                return
            fit = next((m.get("score") for m in read_json(self.paths.latest_matches, []) if m.get("key") == key), None)
            role = f"{application.company}'s {application.title}"
            score = f" (fit {fit})" if fit is not None else ""
            text = {
                "submitted": (f"Recorded an application made elsewhere to {role}." if application.adapter == "elsewhere"
                              else f"Submitted an application to {role}{score}, "
                                   f"{'automatically' if application.auto else 'after review'}."),
                "skipped": f"Skipped {role}{score}.",
                "approved": f"Approved the application to {role}{score}.",
                "interview": f"{role} led to an interview.",
                "assessment": f"{role} led to an assessment.",
                "offer": f"{role} led to an offer.",
                "rejected": f"{role} ended in a rejection.",
            }.get(status, "")
        else:
            return
        if text:
            learning.retain("jobs", text, context="job application outcome")

    def watch(self, since: datetime) -> list[Event]:
        """Inbox updates since the last check: interviews, assessments, and offers notify at once (FR-E1)."""
        return [Event(update.ref, update.say(), level="notify" if update.urgent else "info")
                for update in self.scan_inbox(since)]

    def _alert_messages(self, settings: JobsSettings, now: datetime) -> list[codes.Message]:
        """Recent job-alert emails from the alerts mailbox, or none when it isn't set up."""
        alerts = settings.sources.email_alerts
        if not (alerts.imap_host and alerts.user):
            return []
        try:
            password = self.accounts.imap_password(alerts.user)
            if not password:
                return []
            return self.read_inbox(host=alerts.imap_host, user=alerts.user, password=password,
                                   since=now - timedelta(days=2), mailbox=alerts.mailbox, limit=30)
        except (codes.CodeSourceError, AccountsError) as exc:
            log.warning("The job-alert mailbox couldn't be read: %s", exc)
            return []

    def scan_inbox(self, since: datetime) -> list[inbox.Update]:
        try:
            settings = load_jobs_settings(self.paths)
            profile = load_profile(self.paths)
        except ConfigError:
            return []
        alerts = settings.sources.email_alerts
        if not (alerts.imap_host and alerts.user) or self.ctx.llm is None:
            return []
        try:
            password = self.accounts.imap_password(alerts.user)
            if not password:
                return []
            found = self.read_inbox(host=alerts.imap_host, user=alerts.user, password=password, since=since,
                                    mailbox=settings.sources.confirmation_mailbox, limit=50)
        except (codes.CodeSourceError, AccountsError) as exc:
            log.warning("The inbox couldn't be checked: %s", exc)
            return []
        fresh = [m for m in inbox.relevant(found) if not self.history.has_event(inbox.message_ref(m))]
        results = inbox.classify(self.ctx.llm, settings.models.score, fresh, contact(profile))
        return inbox.apply(self.history, self.ctx.log, results)

    def metrics(self) -> list[Metric]:
        return [
            Metric("applications", "applications submitted", self._applications_since),
            Metric("interviews", "interview requests from employers",
                   lambda since: self._events_since("interview", since)),
            Metric("offers", "job offers received", lambda since: self._events_since("offer", since)),
        ]

    def models(self) -> list[str]:
        try:
            chosen = load_jobs_settings(self.paths).models
        except ConfigError:
            return []
        found: list[str] = []
        for setting in (chosen.score, chosen.map_fields, chosen.verify, chosen.tailor):
            found += [setting] if isinstance(setting, str) else list(setting)
        return found

    def doctor(self) -> list[Check]:
        checks = []
        try:
            load_jobs_settings(self.paths)
            checks.append(Check("jobs settings", True, str(self.paths.settings)))
        except ConfigError as exc:
            checks.append(Check("jobs settings", False, str(exc), "Fix the setting it names."))
        try:
            profile = load_profile(self.paths)
            empty = [key for key in ("name", "email", "phone") if not str(profile.get(key) or "").strip()]
            checks.append(Check("profile", not empty, "complete" if not empty else f"still empty: {', '.join(empty)}",
                                f"Fill these in {self.paths.profile}."))
        except ConfigError as exc:
            checks.append(Check("profile", False, str(exc), "Run `assistant jobs init`."))
        try:
            alerts = load_jobs_settings(self.paths).sources.email_alerts
        except ConfigError:
            return checks
        if alerts.imap_host and alerts.user:
            try:
                present = bool(self.accounts.imap_password(alerts.user))
            except AccountsError as exc:
                checks.append(Check("IMAP password", False, str(exc), "Run `pip install keyring`."))
                return checks
            checks.append(Check("IMAP password", present, "in the Keychain" if present else "not in the Keychain",
                                f"Run `security add-generic-password -s jobagent:imap -a {alerts.user} -w`."))
        return checks

    def _status(self, _slots: Mapping[str, str]) -> Reply:
        summary = last_run(self.paths.last_run)
        paused = self.pause_state.paused_until()
        say = f"{self.history.submitted_today(auto_only=False)} applications submitted today."
        if paused:
            say += f" Applying is paused until {paused:%A}."
        show = "\n".join(f"- {key.replace('_', ' ')}: {value}" for key, value in (summary or {}).items())
        return Reply(say, show or "No run has finished yet.")

    def _find(self, _slots: Mapping[str, str]) -> Result:
        return Task("looking for jobs", self.find_jobs, "I'll look for jobs and tell you what I find.")

    def find_jobs(self) -> Reply:
        """Discover, filter, score, and record: the search half of a run."""
        try:
            settings = load_jobs_settings(self.paths)
            profile = load_profile(self.paths)
            resume = hide_contacts(self.paths.master_tex.read_text(encoding="utf-8"), contact(profile)).text
        except (ConfigError, PrivacyError, OSError) as exc:
            return Reply("I couldn't search yet: the job applier isn't set up.", str(exc))
        watchlist = discovery_module.Watchlist(self.paths.watchlist)
        boards = [board for board in map(discovery_module.board_from_url, settings.sources.ats_watchlist) if board]
        watchlist.merge(boards)
        found = discovery_module.discover(watchlist, fetch=self.fetch,
                                          simplify_url=discovery_module.SIMPLIFY_URL if settings.sources.github_lists
                                          else None)
        now = datetime.now().astimezone()
        jobs = list(found.jobs)
        if self.ctx.llm is not None:
            alerts = self._alert_messages(settings, now)
            more = leads.gather(llm=self.ctx.llm, models=settings.models.score, who=contact(profile), fetch=self.fetch,
                                watchlist=watchlist, state=self.paths.data / "leads.json",
                                hacker_news=settings.sources.hn_whos_hiring, alerts=alerts)
            known = {job.key for job in jobs}
            jobs += [job for job in more if job.key not in known]
        kept, dropped = filter_jobs(jobs, settings.search, self.history, today=now.date())
        notes = [note.text for note in self._memory().all()] if self._memory() else []
        if self.ctx.llm is None:
            return Reply("I couldn't score jobs: no model is available.")
        ranking = rank(self.ctx.llm, settings.models.score, resume=resume, wants=preferences(settings.search, notes),
                       jobs=kept, fit_min=settings.policy.fit_min)
        for item in ranking.ranked:
            self.history.record(company=item.job.company, title=item.job.title, url=item.job.url, status="queued")
        for job, _why in ranking.skipped:
            self.history.record(company=job.company, title=job.title, url=job.url, status="skipped")
        write_digest(self.paths, ranking, dropped, now=now)
        save_last_run(self.paths.last_run, {"finished": now.isoformat(timespec="seconds"), "found": len(jobs),
                                            "matches": len(ranking.ranked), "skipped": len(ranking.skipped),
                                            "waiting": len(ranking.waiting), "problems": len(found.problems)})
        if not ranking.ranked:
            return Reply("I didn't find any new matches this time.", "\n".join(f"- {p}" for p in found.problems))
        best = ranking.ranked[0]
        say = (f"I found {len(ranking.ranked)} new match{'es' if len(ranking.ranked) != 1 else ''}. The best is "
               f"{best.job.company}'s {best.job.title}, at fit {best.fit.score}.")
        show = "\n".join(f"- **{item.job.company}**, [{item.job.title}]({item.job.url}), fit {item.fit.score}"
                         for item in ranking.ranked[:10])
        return Reply(say, show)

    def _apply(self, slots: Mapping[str, str]) -> Result:
        limit = number(slots.get("count", "")) or 10
        return Task("applying to jobs", lambda: self.run_once(limit=limit),
                    f"I'll look for jobs and apply to up to {limit}. I'll tell you how it went.")

    def _apply_job(self, slots: Mapping[str, str]) -> Result:
        wanted = set(tokens(slots.get("job", "")))
        matches: list[dict[str, Any]] = read_json(self.paths.latest_matches, [])
        scored = sorted(((len(wanted & set(tokens(f"{m['company']} {m['title']}"))), m) for m in matches),
                        key=lambda pair: -pair[0])
        if not scored or scored[0][0] == 0:
            return Reply("I couldn't find that job among the current matches.")
        best = scored[0][1]
        return Task(f"applying to {best['company']}", lambda: self.run_once(limit=1, only=best["key"], search=False),
                    f"I'll apply to {best['company']}'s {best['title']}.")

    def _queue(self, _slots: Mapping[str, str]) -> Reply:
        waiting = ReviewQueue(self.paths.queue, history=self.history).items("waiting")
        if not waiting:
            return Reply("Nothing is waiting for your review.")
        lines = [f"- **{i.job['company']}**, {i.job['title']}: {'; '.join(i.reasons) or 'ready'}" for i in waiting]
        return Reply(f"{len(waiting)} application{'s are' if len(waiting) != 1 else ' is'} waiting for your review.",
                     "\n".join(lines))

    def _answer(self, _slots: Mapping[str, str]) -> Result:
        review = Review(self.paths, history=self.history, log=self.ctx.log)
        return AnsweringDialog(review, review.waiting())

    def _review(self, _slots: Mapping[str, str]) -> Reply:
        link = self.open_review(self.ctx.home)
        return Reply("The review screen is open on the Mac.", f"[Open the review screen]({link})")

    def runner(self, settings: JobsSettings | None = None) -> Runner:
        chosen = settings or load_jobs_settings(self.paths)
        if self.ctx.llm is None:
            raise ConfigError("No model is available to the job applier.")
        return Runner(paths=self.paths, settings=chosen, profile=load_profile(self.paths), llm=self.ctx.llm,
                      history=self.history, log=self.ctx.log, open_page=lambda: self.open_page(chosen),
                      compile_fn=self.compile_fn, clock=self.clock, adapters=self.adapters, accounts=self.accounts,
                      code_sources=lambda page: self.code_sources(chosen, page), decisions=self.ctx.decisions)

    def _code_sources(self, settings: JobsSettings, page: Any) -> list[Any]:
        """The verification code sources the settings name, in order (FR-G7)."""
        domains = settings.verification.sender_domains
        alerts = settings.sources.email_alerts
        sources: list[Any] = []
        for name in settings.verification.sources:
            if name == "imap" and alerts.imap_host and alerts.user:
                def imap(since: datetime) -> str | None:
                    password = self.accounts.imap_password(alerts.user)
                    if not password:
                        raise codes.CodeSourceError("The IMAP password isn't in the Keychain as jobagent:imap.")
                    found = codes.imap_messages(host=alerts.imap_host, user=alerts.user, password=password,
                                                since=since, mailbox=settings.sources.confirmation_mailbox)
                    return codes.find_code(found, since=since, domains=domains)
                sources.append(imap)
            elif name == "sms":
                sources.append(lambda since: codes.find_text_code(codes.messages_db(since=since), since=since,
                                                                  domains=domains))
            elif name == "webmail":
                tab = page.context.new_page()
                sources.append(lambda since, tab=tab: codes.find_code(
                    codes.webmail_messages(tab, since=since, domains=domains), since=since, domains=domains))
        return sources

    def evaluate(self, candidate: str, *, step: str = "both") -> str:
        """Compare ``candidate`` with the current models for mapping and claim checks (FR-G17)."""
        from . import evaluate

        settings = load_jobs_settings(self.paths)
        profile = load_profile(self.paths)
        if self.ctx.llm is None:
            raise ConfigError("No model is available to evaluate with.")
        mapping, claims = [], []
        if step in ("mapping", "both"):
            key = LabelCache(self.paths.label_cache).entries()
            names = sorted(flatten(profile))
            questions = AnswerBank(self.paths.answer_bank).questions("")
            if key:
                mapping = [evaluate.mapping_trial(self.ctx.llm, model, key, profile_names=names,
                                                  bank_questions=questions, decisions=self.ctx.decisions)
                           for model in (settings.models.map_fields, candidate)]
        if step in ("claims", "both"):
            base = hide_contacts(self.paths.master_tex.read_text(encoding="utf-8"), contact(profile)).text
            lines = evaluate.bullets(base)
            if lines:
                claims = [evaluate.claims_trial(self.ctx.llm, model, base=base, lines=lines,
                                                decisions=self.ctx.decisions)
                          for model in (settings.models.verify, candidate)]
        return evaluate.report(mapping, claims)

    def run_once(self, *, limit: int, only: str = "", search: bool = True) -> Reply:
        """A run: search (unless told not to), then apply to up to ``limit`` jobs."""
        found = self.find_jobs() if search else None
        if self.pause_state.paused_until() is not None:
            return Reply("Applying is paused, so I only searched." + (f" {found.say}" if found else ""))
        try:
            outcomes = self.runner().apply(limit=limit, only=only)
        except AlreadyRunning:
            return Reply("A run is already going; I'll leave it to finish.")
        except (ConfigError, OSError) as exc:
            return Reply("I couldn't apply yet: the job applier isn't set up.", str(exc))
        except PlanLimitReached as exc:
            if self.ctx.announce is not None:
                self.ctx.announce("The job run stopped: the model account is out of credit.", str(exc))
            return Reply("I stopped the run: the model account is out of credit or at its limit.", str(exc))
        return summarize(outcomes)

    def find_link(self, url: str) -> dict[str, Any] | None:
        """The job at ``url``: from the current matches, or else read from its company's public board."""
        wanted = normalize_url(url)
        matches: list[dict[str, Any]] = read_json(self.paths.latest_matches, [])
        found = next((match for match in matches if normalize_url(match["url"]) == wanted), None)
        if found is not None:
            return found
        board = discovery_module.board_from_url(url)
        if board is None:
            return None
        try:
            jobs = discovery_module.fetch_board(board, fetch=self.fetch)
        except discovery_module.FeedError:
            return None
        job = next((job for job in jobs if normalize_url(job.url) == wanted), None)
        if job is None:
            return None
        match = {"key": job.key, "company": job.company, "title": job.title, "url": job.url, "location": job.location,
                 "score": 0, "summary": "", "country": "", "description": job.description[:8000]}
        write_json(self.paths.latest_matches, [*matches, match])
        return match

    def apply_url(self, url: str, *, force: bool = False) -> Reply:
        """Apply to one job by its link. Its fit isn't scored, so it goes to review unless already approved."""
        match = self.find_link(url)
        if match is None:
            return Reply("I couldn't find that job: only Greenhouse, Lever, and Ashby links still on their board work.")
        application = self.history.get(match["key"])
        if application is not None and application.status in ("submitted", "skipped"):
            if not force:
                return Reply(f"You've already {'applied to' if application.status == 'submitted' else 'skipped'} "
                             f"{match['company']}'s {match['title']}. Use --force to apply again.")
            self.history.set_status(match["key"], "queued")
        else:
            self.history.record(company=match["company"], title=match["title"], url=match["url"], status="queued")
        return self.run_once(limit=1, only=match["key"], search=False)

    def agent_apply(self, url: str, *, confirm: Callable[[str], bool], client: Any = None) -> Reply:
        """Apply with the browser agent, in a run the owner is watching (FR-G16); off unless browser_agent is on."""
        from ...core.webagent import is_local
        from .agent import BrowserAgent

        settings = load_jobs_settings(self.paths)
        if not settings.browser_agent.enabled:
            raise ConfigError(f"{self.paths.settings}: browser_agent is off; set enabled: true to use it.")
        model = settings.browser_agent.model or load_settings(Home(self.ctx.home)).browser.model
        match = self.find_link(url) or {"key": f"agent:{normalize_url(url)}", "company": urlsplit(url).hostname or "",
                                        "title": "a role", "url": url, "score": 0, "description": ""}
        runner = self.runner(settings)
        notes: list[str] = []
        profile = load_profile(self.paths)
        who = contact(profile)
        base = self.paths.master_tex.read_text(encoding="utf-8")
        resume, _ok = runner._resume(match["key"], match, base, hide_contacts(base, who).fields.values(), notes)
        if client is None and not is_local(model):
            try:
                import anthropic  # type: ignore[import-not-found]
            except ImportError:
                raise ConfigError("The browser agent needs the Anthropic SDK: run `pip install anthropic`.") from None
            client = anthropic.Anthropic()
        with self.open_page(settings) as page:
            page.goto(url, wait_until="domcontentloaded")
            result = BrowserAgent(client=client, model=model, page=page, url=url, profile=profile, resume=resume,
                                  confirm=confirm, llm=self.ctx.llm).run()
        if result.submitted:
            company = match["company"] or urlsplit(url).hostname or "the company"
            self.history.record(company=company, title=match["title"], url=url, adapter="agent", status="submitted")
        return Reply(result.summary or ("Submitted." if result.submitted else "Not submitted."),
                     "\n".join(f"- Refused: {item}" for item in result.refused))

    def _matches(self, _slots: Mapping[str, str]) -> Reply:
        matches: list[dict[str, Any]] = read_json(self.paths.latest_matches, [])
        if not matches:
            return Reply("There are no matches yet. Say \"find jobs\" to look.")
        best = matches[0]
        return Reply(f"Your best match is {best['company']}'s {best['title']}, at fit {best['score']}.",
                     "\n".join(f"- **{m['company']}**, [{m['title']}]({m['url']}), fit {m['score']}" for m in matches))

    def _pause(self, slots: Mapping[str, str]) -> Result:
        days = number(slots.get("days", ""))
        if not days or days < 1:
            return Reply("For how many days should I pause applying?", follow_up=True)

        def pause() -> Reply:
            until = self.pause_state.pause(days)
            self.ctx.log.record("jobs", "pause", days=days)
            return Reply(f"Applying is paused until {until:%A, %B} {until.day}. I'll keep looking for jobs.")

        return Confirm(f"Pause applying for {days} day{'s' if days != 1 else ''}", run=pause)

    def _resume(self, _slots: Mapping[str, str]) -> Reply:
        self.pause_state.resume()
        self.ctx.log.record("jobs", "resume")
        return Reply("Applying is back on.")

    def _applied(self, slots: Mapping[str, str]) -> Reply:
        company, title = slots.get("company", "").strip(), slots.get("title", "").strip()
        if not company or not title:
            return Reply("Which company and role did you apply to?", follow_up=True)
        self.history.record(company=company, title=title, adapter="elsewhere", status="submitted")
        return Reply(f"Got it: {company}, {title}. I won't apply there again.")

    def _memory(self) -> Memory | None:
        return self.ctx.memory

    def _applications_since(self, since: datetime) -> int:
        return self.history.applied_since(since)

    def _events_since(self, kind: str, since: datetime) -> int:
        return sum(1 for event in self.history.events(since) if event.kind == kind)
