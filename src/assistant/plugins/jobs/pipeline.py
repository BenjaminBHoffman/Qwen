"""Applying (FR-G3 to FR-G9, FR-G15): approved jobs first, then the best new matches, one at a time.

For each job: tailor the resume (or reuse the approved one), open the site's adapter, read and map the fields, fill
them, and put the result through the submit gate. A job the gate allows is submitted, and counts only when the
confirmation page appears; any other job goes to the review queue with its reasons, its fills, and a screenshot.

Guarantees:
- One run at a time (``data/jobs/run.lock``). Paused means searching continues and applying waits (FR-G13).
- No personal value reaches a model: tailoring sees placeholders, mapping sees field names, drafts see the
  placeholdered resume (NFR-1.1). Each model call is tagged ``job:<key>`` for cost per application (FR-I3).
- Running out of credit stops the run at once (NFR-5.3); any other failure is recorded for that job, and the run
  moves on (NFR-7.2).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from playwright.sync_api import Page

from ...core.actionlog import ActionLog
from ...core.fsutil import PRIVATE, read_json, write_atomic
from ...core.llm import LLM, PlanLimitReached
from ...core.plugin import Reply
from ...core.telemetry import Telemetry
from .adapters.ashby import AshbyAdapter
from .adapters.base import Adapter, AdapterError, Applicant, SignupBlocked
from .adapters.greenhouse import GreenhouseAdapter
from .adapters.lever import LeverAdapter
from .adapters.workday import WorkdayAdapter
from .ats import TermCache, extract_terms
from .browser import render_pdf
from .codes import wait_for_code
from .config import JobsPaths, JobsSettings, contact
from .control import Pause, RunLock, save_last_run
from .forms import AnswerBank, Fill, LabelCache, draft_answer, flatten, map_fields, resolve
from .gating import Candidate, decide
from .history import History
from .latex_tailor import Compiled, compile_tex, hide_contacts, restore_contacts, tailor, text_check
from .review_queue import QueueItem, ReviewQueue
from .structured import load_master, tailor_structured

log = logging.getLogger(__name__)
ADAPTERS: tuple[Adapter, ...] = (GreenhouseAdapter(), LeverAdapter(), AshbyAdapter(), WorkdayAdapter())
Result = Literal["submitted", "queued", "skipped", "failed"]


@dataclass(frozen=True)
class Outcome:
    key: str
    company: str
    title: str
    result: Result
    reasons: tuple[str, ...] = ()


def adapter_for(url: str, adapters: Sequence[Adapter] = ADAPTERS) -> Adapter | None:
    return next((adapter for adapter in adapters if adapter.matches(url)), None)


class Runner:
    def __init__(
        self,
        *,
        paths: JobsPaths,
        settings: JobsSettings,
        profile: Mapping[str, Any],
        llm: LLM,
        history: History,
        log: ActionLog,
        open_page: Callable[[], AbstractContextManager[Page]],
        compile_fn: Callable[[str], Compiled] = compile_tex,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        adapters: Sequence[Adapter] = ADAPTERS,
        accounts: Any = None,
        decisions: Any = None,
        code_sources: Callable[[Page], Sequence[Callable[[datetime], str | None]]] = lambda _page: (),
    ) -> None:
        self.paths, self.settings, self.profile, self.llm = paths, settings, profile, llm
        self.history, self.log, self.open_page = history, log, open_page
        self.compile_fn, self.clock, self.adapters = compile_fn, clock, adapters
        self.accounts, self.code_sources, self.decisions = accounts, code_sources, decisions
        self.render_pdf = render_pdf
        self.queue = ReviewQueue(paths.queue, history=history, log=log)

    def apply(self, *, limit: int, only: str = "") -> list[Outcome]:
        if Pause(self.paths.pause).paused_until() is not None:
            return []
        approved = self.queue.items("approved")
        chosen: list[tuple[Mapping[str, Any], QueueItem | None]] = [(item.job, item) for item in approved]
        for match in read_json(self.paths.latest_matches, []):
            application = self.history.get(match["key"])
            if application is not None and application.status == "queued" and self.queue.get(match["key"]) is None:
                chosen.append((match, None))
        if only:
            chosen = [pair for pair in chosen if pair[0]["key"] == only]
        outcomes: list[Outcome] = []
        with RunLock(self.paths.run_lock), self.open_page() as page:
            for match, item in chosen[:limit]:
                with Telemetry.tag(f"job:{match['key']}"):
                    try:
                        outcomes.append(self.apply_one(page, match, item))
                    except PlanLimitReached:
                        raise
                    except Exception as exc:
                        log.exception("Applying to %s failed", match["key"])
                        outcomes.append(Outcome(match["key"], match["company"], match["title"], "failed", (str(exc),)))
        save_last_run(self.paths.last_run, {"finished": self.clock().isoformat(timespec="seconds"),
                                            **{result: sum(1 for o in outcomes if o.result == result)
                                               for result in ("submitted", "queued", "skipped", "failed")}})
        return outcomes

    def apply_one(self, page: Page, match: Mapping[str, Any], item: QueueItem | None = None) -> Outcome:
        key, company, title, url = match["key"], match["company"], match["title"], match["url"]
        adapter = adapter_for(url, self.adapters)
        if adapter is None:
            self.history.record(company=company, title=title, url=url, status="skipped")
            return Outcome(key, company, title, "skipped", ("No adapter handles this site yet.",))
        who = contact(dict(self.profile))
        hidden = None
        if self.settings.resume.format == "structured":
            master = load_master(self.paths.master_yaml)
            base_tex, resume_text = "", "\n".join(t for entry in master.entries for t in entry.bullets.values())
            expected = {name for name in ("name", "email", "phone", "location", "linkedin") if getattr(who, name)}
        else:
            base_tex = self.paths.master_tex.read_text(encoding="utf-8")
            hidden = hide_contacts(base_tex, who)
            resume_text, expected = hidden.text, set(hidden.fields.values())
        notes: list[str] = []
        if item is not None and Path(item.resume_pdf).exists():
            resume_path, resume_ok = Path(item.resume_pdf), item.resume_ok
        else:
            resume_path, resume_ok = self._resume(key, match, base_tex, expected, notes)
        overrides = item.overrides if item is not None else {}
        adapter.prepare(Applicant(email=str(self.profile.get("email") or ""), profile=self.profile,
                                  accounts=self.accounts,
                                  wait_for_code=lambda since: wait_for_code(self.code_sources(page), since=since),
                                  clock=self.clock))
        try:
            adapter.open(page, url)
        except SignupBlocked as exc:
            return Outcome(key, company, title, "failed", (str(exc),))
        except AdapterError as exc:
            return Outcome(key, company, title, "failed", (str(exc),))
        bank, cache = AnswerBank(self.paths.answer_bank), LabelCache(self.paths.label_cache)

        def draft(field: Any) -> str | None:
            text = draft_answer(self.llm, self.settings.models.tailor, question=field.label, resume=resume_text,
                                company=company)
            if not text:
                return None
            return (restore_contacts(text, hidden).text if hidden is not None else text).strip()

        fills: list[Fill] = []
        problems: list[str] = []
        reached_end = False
        while True:
            fields = adapter.fields(page)
            unmapped = [field for field in fields if field.kind != "file" and cache.get(field) is None]
            mapping = map_fields(self.llm, self.settings.models.map_fields, unmapped,
                                 profile_names=sorted(flatten(self.profile)),
                                 bank_questions=bank.questions(company), decisions=self.decisions) if unmapped else {}
            step = resolve(fields, mapping=mapping, cache=cache, profile=self.profile, bank=bank, company=company,
                           country=str(match.get("country", "")), draft=draft)
            step = [replace(fill, value=overrides[fill.key], tier="data", source="owner") if fill.key in overrides
                    else fill for fill in step]
            answers = {fill.key: fill.value for fill in step
                       if fill.value is not None and fill.tier in ("data", "generated")}
            problems += adapter.fill(page, answers, resume_path)
            fills += step
            if adapter.is_last_step(page):
                reached_end = True
                break
            blocking = [fill for fill in step if fill.required and fill.tier in ("unresolved", "always_ask")]
            if blocking or problems:
                break
            errors = adapter.next_step(page)
            if errors:
                problems += errors
                break
        if not reached_end:
            problems.append("The form has more steps after this one; they'll be filled once these answers are in.")
        candidate = Candidate(
            company=company, adapter=adapter.name, fit=int(match.get("score", 0)),
            required_unknown=tuple(fill.label for fill in fills if fill.required and fill.tier == "unresolved"),
            always_ask_unanswered=tuple(fill.label for fill in fills if fill.tier == "always_ask"),
            drafts=sum(1 for fill in fills if fill.tier == "generated"), drafts_reviewed=item is not None,
            resume_check_passed=resume_ok, approved=item is not None,
        )
        decision = decide(candidate, self.settings.policy.gate_policy(),
                          self.history.counts(company=company, adapter=adapter.name), self.clock())
        reasons = [reason.text for reason in decision.reasons] + problems
        if decision.submit and not problems:
            submission = adapter.submit(page)
            if submission.confirmed:
                self.history.record(company=company, title=title, url=url, adapter=adapter.name, status="submitted",
                                    auto=item is None)
                self.queue.submitted(key)
                return Outcome(key, company, title, "submitted")
            reasons = list(submission.errors)
        shot = self.paths.queue / f"{key.replace(':', '__')}.png"
        write_atomic(shot, adapter.screenshot(page), mode=PRIVATE)
        self.queue.save(QueueItem(key=key, job=dict(match), adapter=adapter.name, reasons=reasons,
                                  notes=notes + (item.notes if item else []), resume_pdf=str(resume_path),
                                  resume_ok=resume_ok, fills=[asdict(fill) for fill in fills], screenshot=str(shot),
                                  overrides=dict(overrides)))
        return Outcome(key, company, title, "queued", tuple(reasons))

    def _resume(self, key: str, match: Mapping[str, Any], base_tex: str, expected: Any,
                notes: list[str]) -> tuple[Path, bool]:
        posting = f"{match['company']}, {match['title']}\n\n{match.get('description', '')}"
        terms = TermCache(self.paths.ats_cache).terms_for(
            posting, lambda text: extract_terms(self.llm, self.settings.models.score, text))
        resume = self.settings.resume
        if resume.format == "structured":
            made = tailor_structured(self.llm, tailor_models=self.settings.models.tailor,
                                     verify_models=self.settings.models.verify,
                                     prompt=self.paths.tailor_prompt.read_text(encoding="utf-8"),
                                     master=load_master(self.paths.master_yaml), contact=contact(dict(self.profile)),
                                     posting=posting, render_pdf=self.render_pdf, decisions=self.decisions)
        else:
            made = tailor(self.llm, tailor_models=self.settings.models.tailor,
                          verify_models=self.settings.models.verify,
                          prompt=self.paths.tailor_prompt.read_text(encoding="utf-8"), base_tex=base_tex,
                          contact=contact(dict(self.profile)), posting=posting, terms=terms,
                          ats_target=resume.ats_target, fix_rounds=resume.fix_rounds,
                          web_research=resume.web_research, compile_fn=self.compile_fn, decisions=self.decisions)
        if made.reverted:
            notes.append("Your own resume is used, because the tailored one had problems: " + "; ".join(made.problems))
        elif made.problems:
            notes += list(made.problems)
        if made.ats is not None:
            notes.append(made.ats.describe(resume.ats_target))
        path = self.paths.latex_cache / f"{key.replace(':', '__')}.pdf"
        write_atomic(path, made.pdf, mode=PRIVATE)
        most = 1 if resume.format == "structured" else made.pages
        problems = text_check(made.pdf, contact(dict(self.profile)), pages=made.pages, max_pages=most,
                              expected=set(expected))
        notes += problems
        return path, not problems


def summarize(outcomes: Sequence[Outcome]) -> Reply:
    if not outcomes:
        return Reply("There was nothing to apply to.")
    counts = {result: sum(1 for o in outcomes if o.result == result) for result in ("submitted", "queued", "failed")}
    parts = [f"{counts['submitted']} submitted"] if counts["submitted"] else []
    if counts["queued"]:
        parts.append(f"{counts['queued']} waiting for your review")
    if counts["failed"]:
        parts.append(f"{counts['failed']} failed")
    lines = [f"- {o.company}, {o.title}: {o.result}" + (f" ({'; '.join(o.reasons)})" if o.reasons else "")
             for o in outcomes]
    return Reply(("Done: " + ", ".join(parts) + ".") if parts else "Nothing was submitted.", "\n".join(lines))
