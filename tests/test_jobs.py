"""The job applier's settings, filtering, fit scoring, and capability (FR-G2, FR-C4, NFR-1.1, NFR-3.3)."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from assistant.core.llm import LLM, Completion, PlanLimitReached, Request
from assistant.core.modelref import ModelRef
from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import ConfigError
from assistant.core.telemetry import Telemetry
from assistant.plugins.jobs import discovery
from assistant.plugins.jobs.config import JobsPaths, JobsSettings, Search, init_jobs, load_jobs_settings
from assistant.plugins.jobs.discovery import FeedError, Job
from assistant.plugins.jobs.history import History
from assistant.plugins.jobs.matching import filter_jobs, filter_reason, preferences, rank, score_fit, write_digest
from assistant.plugins.jobs.plugin import JobsPlugin
from assistant.voice.assistant import ASK, Assistant
from tests.helpers import TempDirTestCase, make_home

TODAY = date(2026, 12, 14)
PROFILE = ("name: Jordan Rivera\nemail: jordan.rivera@example.com\nphone: \"+1 (555) 010-4477\"\n"
           "location: Boston, MA\n")
RESUME = ("\\documentclass{article}\\begin{document}Jordan Rivera, Boston, MA, +1~(555)~010~4477, "
          "jordan.rivera@example.com. Built Python pipelines on Airflow.\\end{document}\n")


def _job(title: str, **fields: Any) -> Job:
    base = {"company": "Acme", "title": title, "url": f"https://boards.greenhouse.io/acme/jobs/{abs(hash(title))}",
            "location": "Boston, MA", "posted": "2026-12-10"}
    return Job(**{**base, **fields})


@dataclass
class FakeScorer:
    """Scores postings by title; anything unknown gets an unusable reply. Records every prompt it's shown."""

    scores: dict[str, Any] = field(default_factory=dict)
    prompts: list[str] = field(default_factory=list)
    sees_schema: bool = True

    def complete(self, ref: ModelRef, request: Request) -> Completion:
        prompt = request.messages[0].content
        self.prompts.append(prompt)
        found = re.search(r"Title: (.+)", prompt)
        answer = self.scores.get(found.group(1).strip() if found else "", "not json")
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            answer = {"score": answer, "country": "US", "matched": ["Python"], "missing": [], "dealbreaker": "",
                      "summary": "A good fit."}
        return Completion(answer if isinstance(answer, str) else json.dumps(answer))


class FilterTests(TempDirTestCase):
    def test_hard_filters(self) -> None:
        search = Search(titles_include=["engineer"], titles_exclude=["senior"], locations=["Boston", "Remote"],
                        max_age_days=30, exclude_companies=["Initech, Inc."])
        cases = {
            _job("Data Engineer"): None,
            _job("Data Analyst"): "isn't one you're looking for",
            _job("Senior Data Engineer"): "includes \"senior\"",
            _job("Data Engineer", location="Austin, TX"): "location",
            _job("Data Engineer", location="Austin, TX", remote=True): None,
            _job("Data Engineer", posted="2026-10-01"): "older than 30 days",
            _job("Data Engineer", company="Initech"): "exclude list",
        }
        for job, expected in cases.items():
            with self.subTest(job=job.title, where=job.location, company=job.company):
                reason = filter_reason(job, search, today=TODAY)
                self.assertEqual(reason, None) if expected is None else self.assertIn(expected, reason or "")

    def test_jobs_already_handled_are_removed_by_key_or_url(self) -> None:
        history = History(self.tmp / "agent.db")
        history.record(company="Acme", title="Data Engineer", status="submitted")
        history.record(company="Other", title="Other", url="https://boards.greenhouse.io/acme/jobs/9", status="skipped")
        jobs = [_job("Data Engineer"), _job("ML Engineer", url="https://boards.greenhouse.io/acme/jobs/9?gh_src=x"),
                _job("Platform Engineer")]
        kept, dropped = filter_jobs(jobs, Search(), history, today=TODAY)
        self.assertEqual(([job.title for job in kept], dropped), (["Platform Engineer"],
                                                                 Counter({"already applied to or skipped": 2})))


class ScoringTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scorer = FakeScorer()
        self.telemetry = Telemetry(self.tmp / "telemetry.db", enabled=True)
        self.llm = LLM({"local": self.scorer}, telemetry=self.telemetry)

    def test_the_model_sees_placeholders_preferences_and_the_posting_as_data(self) -> None:
        self.scorer.scores["Data Engineer"] = 88
        job = _job("Data Engineer", description="Apply via https://example.com/apply?token=abc123")
        wants = preferences(Search(titles_include=["engineer"]), ["I only want remote roles"])
        fit = score_fit(self.llm, "local/qwen4", resume="PLACEHOLDERNAME built pipelines.", wants=wants, job=job)
        self.assertEqual(fit.score if fit else None, 88)
        prompt = self.scorer.prompts[0]
        for piece in ("<data>", "PLACEHOLDERNAME built pipelines.", "- I only want remote roles",
                      "Title: Data Engineer",
                      "token=REDACTED", "</data>"):
            self.assertIn(piece, prompt)
        self.assertEqual(self.telemetry.report().applications, 1)

    def test_ranking_skips_low_fits_and_dealbreakers_and_keeps_unscored_for_later(self) -> None:
        self.scorer.scores.update({"A": 91, "B": 72, "C": 40,
                                   "D": {"score": 95, "country": "US", "matched": [], "missing": [],
                                         "dealbreaker": "Requires relocation", "summary": "Strong, but on site."}})
        jobs = [_job(title) for title in ("B", "A", "C", "D", "E")]
        with self.assertLogs("assistant.core.llm", level="WARNING"):
            ranking = rank(self.llm, "local/qwen4", resume="r", wants="w", jobs=jobs, fit_min=60)
        self.assertEqual([item.job.title for item in ranking.ranked], ["A", "B"])
        self.assertEqual([(job.title, why) for job, why in ranking.skipped],
                         [("C", "fit 40 is below 60"), ("D", "dealbreaker: Requires relocation")])
        self.assertEqual([job.title for job in ranking.waiting], ["E"])
        paths = JobsPaths(self.tmp)
        digest = write_digest(paths, ranking, Counter({"its title includes \"senior\"": 3}),
                              now=datetime(2026, 12, 14, 10, tzinfo=UTC))
        self.assertIn("## Waiting to be scored", digest.read_text())
        self.assertEqual([m["title"] for m in json.loads(paths.latest_matches.read_text())], ["A", "B"])

    def test_running_out_of_credit_stops_the_run(self) -> None:
        self.scorer.scores["A"] = PlanLimitReached("credit_balance_exhausted")
        with self.assertLogs("assistant.core.llm", level="WARNING"), self.assertRaises(PlanLimitReached):
            rank(self.llm, "local/qwen4", resume="r", wants="w", jobs=[_job("A"), _job("B")], fit_min=60)


class ConfigTests(TempDirTestCase):
    def test_examples_hold_the_defaults_and_decision_models_cant_write(self) -> None:
        paths = JobsPaths(self.tmp)
        self.assertEqual(len(init_jobs(paths)), 6)
        self.assertEqual(load_jobs_settings(paths), JobsSettings())
        self.assertEqual(init_jobs(paths), [])
        policy = JobsSettings().policy.gate_policy()
        self.assertEqual((policy.fit_auto, policy.daily_cap, str(policy.active_hours[1])), (80, 15, "21:00:00"))
        for text, expected in (("models:\n  tailor: kev/default\n", "decision model"),
                               ("models:\n  score: [kev/default, local/qwen4]\n", "decision model"),
                               ("policy:\n  active_hours: [\"9am\", \"5pm\"]\n", "active_hours"),
                               ("search:\n  titels_include: [x]\n", "isn't a setting")):
            with self.subTest(text=text):
                paths.settings.write_text(text)
                with self.assertRaises(ConfigError) as caught:
                    load_jobs_settings(paths)
                self.assertIn(expected, str(caught.exception))
        paths.settings.write_text("models:\n  map_fields: [kev/default, local/qwen4]\n")
        self.assertEqual(load_jobs_settings(paths).models.map_fields, ["kev/default", "local/qwen4"])


SETTINGS = "plugins: [jobs]\nbrain:\n  model: local/qwen4\nnotify:\n  desktop: false\n"
FEEDS = {
    "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": {"jobs": [
        {"title": "Data Engineer", "location": {"name": "Boston, MA"}, "updated_at": "2026-12-10T10:00:00-05:00",
         "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "content": "&lt;p&gt;Python, Airflow&lt;/p&gt;"},
        {"title": "Sales Lead", "location": {"name": "Boston, MA"}, "updated_at": "2026-12-10T10:00:00-05:00",
         "absolute_url": "https://boards.greenhouse.io/acme/jobs/2", "content": ""},
    ]},
    discovery.SIMPLIFY_URL: [],
}


class PluginTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scorer = FakeScorer(scores={"Data Engineer": 86, "Sales Lead": 30})
        self.home = make_home(self.tmp, SETTINGS)
        self.paths = JobsPaths(self.home.root)
        init_jobs(self.paths)
        self.paths.profile.write_text(PROFILE)
        self.paths.master_tex.write_text(RESUME)
        self.paths.settings.write_text("sources:\n  ats_watchlist: [\"https://boards.greenhouse.io/acme\"]\n")
        self.services = start(self.home, backends={"local": self.scorer}, builtin={"jobs": JobsPlugin},
                              notifier=Notifier(desktop=False))
        self.plugin = self.services.plugins[0]
        assert isinstance(self.plugin, JobsPlugin)
        self.plugin.fetch = lambda url: FEEDS[url] if url in FEEDS else (_ for _ in ()).throw(FeedError(url))
        self.assistant = Assistant(self.services)

    def say(self, text: str) -> str:
        return self.assistant.handle(text)[0].say

    def test_finding_jobs_runs_in_the_background_and_records_the_results(self) -> None:
        self.assertEqual(self.say("find jobs"), "I'll look for jobs and tell you what I find.")
        self.assertTrue(self.services.tasks.wait(10))
        _running, _waiting, finished = self.services.tasks.snapshot()
        said = finished[0].result.say if finished[0].result else ""
        self.assertIn("The best is Acme's Data Engineer, at fit 86.", said)
        self.assertEqual(self.plugin.history.get("acme:data-engineer").status, "queued")
        self.assertEqual(self.plugin.history.get("acme:sales-lead").status, "skipped")
        self.assertIn("Acme's Data Engineer", self.say("show my matches"))
        self.assertIn("1 current matches", self.plugin.state())

    def test_no_contact_detail_reaches_the_scoring_model(self) -> None:
        self.plugin.find_jobs()
        joined = "\n".join(self.scorer.prompts)
        self.assertEqual(len(self.scorer.prompts), 2)
        for secret in ("Jordan", "Rivera", "jordan.rivera", "555", "4477"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, joined)
        self.assertIn("PLACEHOLDERNAME", joined)

    def test_pause_resume_applied_status_and_goals(self) -> None:
        self.assertEqual(self.say("pause applying for three days"), f"Pause applying for 3 days. {ASK}")
        self.assertIn("paused until", self.say("yes"))
        self.assertIn("paused until", self.plugin.state())
        self.assertEqual(self.say("resume applying"), "Applying is back on.")
        self.assertIn("0 of 5", self.say("set a goal to submit 5 applications by March"))
        self.assertEqual(self.say("I applied to Globex's data engineer role"),
                         "Got it: Globex, data engineer. I won't apply there again.")
        self.assertTrue(self.plugin.history.already_handled(company="Globex", title="Data Engineer"))
        self.assertIn("1 applications submitted today", self.say("job status") + self.plugin.state())
        self.assertIn("1 of 5", self.say("what are my goals"))

    def test_setup_problems_are_plain_replies_and_the_doctor_names_them(self) -> None:
        self.paths.profile.write_text("name: \"\"\nemail: \"\"\n")
        checks = {check.name: check for check in self.plugin.doctor()}
        self.assertFalse(checks["profile"].ok)
        self.assertIn("name, email, phone", checks["profile"].detail)
        self.paths.master_tex.unlink()
        self.assertIn("isn't set up", self.plugin.find_jobs().say)
