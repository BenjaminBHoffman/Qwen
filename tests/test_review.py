"""The review screen's rules and answering by voice (FR-G10, FR-G11, FR-B4)."""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

from assistant.core.actionlog import ActionLog
from assistant.plugins.jobs import actions, review_screen
from assistant.plugins.jobs.actions import AnsweringDialog, voice_fields
from assistant.plugins.jobs.config import JobsPaths, init_jobs
from assistant.plugins.jobs.forms import Field, LabelCache
from assistant.plugins.jobs.history import History
from assistant.plugins.jobs.review import Review, ReviewError
from assistant.plugins.jobs.review_queue import QueueItem
from tests.helpers import TempDirTestCase

YEARS = ("Less than 2 years", "2-4 years", "5 to 7 years", "8+ years")
FILLS = [
    {"key": "#email", "label": "Email", "value": "jordan.rivera@example.com", "tier": "data", "source": "profile:email",
     "required": True, "kind": "email", "options": []},
    {"key": "#phone", "label": "Phone", "value": None, "tier": "unresolved", "source": "profile:phone",
     "required": True, "kind": "tel", "options": []},
    {"key": "#years", "label": "Years of experience with Python", "value": None, "tier": "unresolved",
     "source": "unmapped", "required": True, "kind": "select", "options": list(YEARS)},
    {"key": "#consent", "label": "I have read the privacy notice", "value": None, "tier": "always_ask",
     "source": "consent not recorded", "required": True, "kind": "checkbox", "options": []},
    {"key": "#ssn", "label": "Social Security Number", "value": None, "tier": "always_ask", "source": "always asks",
     "required": True, "kind": "text", "options": []},
    {"key": "#why", "label": "Why Acme?", "value": "A drafted answer.", "tier": "generated", "source": "draft",
     "required": True, "kind": "textarea", "options": []},
]
PROFILE = "# My details.\nname: Jordan Rivera   # as on my passport\nemail: jordan.rivera@example.com\nphone: \"\"\n"


class ReviewTestCase(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.paths = JobsPaths(self.tmp)
        init_jobs(self.paths)
        self.paths.profile.write_text(PROFILE)
        self.log = ActionLog(self.tmp / "actions.jsonl")
        self.history = History(self.paths.agent_db, log=self.log)
        self.review = Review(self.paths, history=self.history, log=self.log)
        for key, company in (("acme:data-engineer", "Acme"), ("globex:analyst", "Globex")):
            self.history.record(company=company, title=key.split(":")[1], status="queued")
            self.review.queue.save(QueueItem(key=key, job={"key": key, "company": company, "title": "Data Engineer"},
                                             adapter="greenhouse", reasons=["Waiting for you."], notes=[],
                                             resume_pdf="", resume_ok=True, fills=[dict(f) for f in FILLS]))

    def bank(self) -> dict[str, object]:
        return yaml.safe_load(self.paths.answer_bank.read_text())


class RememberTests(ReviewTestCase):
    def test_answers_go_to_the_profile_in_place_or_to_the_answer_bank(self) -> None:
        self.assertEqual(self.review.remember("acme:data-engineer", "#phone", "+1 555 010 4477"),
                         "Saved in your profile as phone.")
        text = self.paths.profile.read_text()
        self.assertIn("name: Jordan Rivera   # as on my passport", text)
        self.assertEqual(yaml.safe_load(text)["phone"], "+1 555 010 4477")
        self.assertEqual(self.review.remember("acme:data-engineer", "#years", "5 to 7 years"),
                         "Saved in your answer bank.")
        self.assertEqual(self.review.remember("acme:data-engineer", "#years", "2-4 years", where="company"),
                         "Saved for Acme only.")
        self.assertEqual(self.bank()["answers"], {"Years of experience with Python": "5 to 7 years"})
        self.assertEqual(self.bank()["by_company"], {"Acme": {"Years of experience with Python": "2-4 years"}})
        self.assertIn("# Answers to questions", self.paths.answer_bank.read_text())
        cached = LabelCache(self.paths.label_cache).get(Field("#years", "Years of experience with Python", "select",
                                                              True, YEARS))
        self.assertEqual((cached.source, cached.name) if cached else None, ("bank", "Years of experience with Python"))
        self.assertNotIn("4477", self.log.path.read_text())

    def test_drafts_and_always_ask_answers_are_never_stored(self) -> None:
        for key in ("#why", "#consent", "#ssn"):
            with self.subTest(key=key), self.assertRaises(ReviewError) as caught:
                self.review.remember("acme:data-engineer", key, "anything")
            self.assertIn("never stored", str(caught.exception))
        with self.assertRaises(ReviewError) as caught:
            self.review.remember("acme:data-engineer", "#years", "6", where="profile")
        self.assertIn("Choose the profile field", str(caught.exception))
        self.review.remember("acme:data-engineer", "#years", "6", where="profile", name="python_years")
        self.assertEqual(yaml.safe_load(self.paths.profile.read_text())["python_years"], "6")

    def test_approving_keeps_the_approved_mappings(self) -> None:
        self.review.approve("acme:data-engineer", {"#consent": True})
        cached = LabelCache(self.paths.label_cache).get(Field("#email", "Email", "email", True))
        self.assertEqual((cached.source, cached.name) if cached else None, ("profile", "email"))
        self.assertEqual(self.history.get("acme:data-engineer").status, "approved")
        self.assertEqual([item.key for item in self.review.waiting()], ["globex:analyst"])


class AnsweringTests(ReviewTestCase):
    def test_only_voice_friendly_questions_are_asked(self) -> None:
        item = self.review.queue.get("acme:data-engineer")
        assert item is not None
        self.assertEqual([q.key for q in voice_fields(item, self.review)], ["#phone", "#years", "#consent"])

    def test_a_full_dialog_with_choices_undo_and_the_next_job(self) -> None:
        dialog = AnsweringDialog(self.review, self.review.waiting())
        opening = dialog.start()
        self.assertIn("6 questions for 2 applications", opening.say)
        self.assertIn("For Acme's Data Engineer: Phone?", opening.say)
        self.assertIn("The choices are Less than 2 years, 2-4 years, 5 to 7 years, or 8+ years.",
                      dialog.handle("+1 555 010 4477").say)
        self.assertIn("I didn't catch which one.", dialog.handle("a dozen").say)
        self.assertIn("Yes or no?", dialog.handle("6").say)
        self.assertIn("Years of experience with Python?", dialog.handle("undo").say)
        dialog.handle("five to seven years")
        moved_on = dialog.handle("yes")
        self.assertIn("For Globex's Data Engineer: Phone?", moved_on.say)
        self.assertIn("I saved 3 answers", dialog.handle("stop").say)
        self.assertTrue(dialog.done)
        item = self.review.queue.get("acme:data-engineer")
        assert item is not None
        self.assertEqual(item.overrides, {"#phone": "+1 555 010 4477", "#years": "5 to 7 years", "#consent": True})
        self.assertEqual(self.bank()["answers"], {"Years of experience with Python": "5 to 7 years"})
        self.assertEqual(yaml.safe_load(self.paths.profile.read_text())["phone"], "+1 555 010 4477")
        self.assertEqual(item.status, "waiting", "approval happens only in the review screen")

    def test_nothing_waiting_ends_at_once_and_the_dialog_never_imports_a_model(self) -> None:
        for key in ("acme:data-engineer", "globex:analyst"):
            self.review.skip(key)
        dialog = AnsweringDialog(self.review, self.review.waiting())
        self.assertEqual(dialog.start().say, "No questions are waiting for you.")
        self.assertTrue(dialog.done)
        tree = ast.parse(Path(actions.__file__).read_text())
        modules = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertFalse(any("llm" in module or "openai" in module for module in modules))


class ScreenTests(TempDirTestCase):
    def test_the_screen_starts_on_localhost_only_and_opens(self) -> None:
        started: list[list[str]] = []
        opened: list[list[str]] = []
        link = review_screen.open_screen(self.tmp, start=lambda args: started.append(list(args)),
                                         open_url=lambda args: opened.append(list(args)), wait=0.2)
        self.assertEqual(link, "http://127.0.0.1:8501/")
        command = started[0]
        self.assertEqual(command[command.index("--server.address") + 1], "127.0.0.1")
        self.assertEqual(command[-2:], ["--home", str(self.tmp)])
        self.assertEqual(opened, [["open", "http://127.0.0.1:8501/"]])
