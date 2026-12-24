"""Verification codes (FR-G7), option matching (FR-G6), and run control (FR-G14)."""

from __future__ import annotations

import ast
import subprocess
import sys
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import assistant.plugins.jobs.codes as codes_module
from assistant.plugins.jobs.codes import Message, extract_code, find_code, from_known_sender
from assistant.plugins.jobs.control import AlreadyRunning, Pause, RunLock, last_run, save_last_run
from assistant.plugins.jobs.forms import match_option
from tests.helpers import TempDirTestCase

ASKED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


class CodeTests(unittest.TestCase):
    def test_codes_are_found_near_trigger_words(self) -> None:
        for text, expected in (("Your Greenhouse verification code is 482913.", "482913"),
                               ("Use 482 913 to verify your email", "482913"), ("Passcode: AB12CD", "AB12CD"),
                               ("Code 4821\nIt expires soon.", "4821"),
                               ("Your code is 482913, valid for 10 minutes.", "482913"),
                               ("Your code is 482913. Again: 482913", "482913")):
            with self.subTest(text=text):
                self.assertEqual(extract_code(text), expected)

    def test_nothing_is_guessed(self) -> None:
        for text in ("Your code is 482913, or use 771204.", "Meet on 2026-12-14 at 10:30; call 415-555-0134.",
                     "Salary $150,000; Job ID 4012345", "No numbers here."):
            with self.subTest(text=text):
                self.assertIsNone(extract_code(text))

    def test_only_known_senders_after_the_request_and_the_newest_wins(self) -> None:
        def mail(sender: str, minutes: int, code: str) -> Message:
            body = f"Your verification code is {code}"
            return Message(sender, "Verify your email", body, ASKED + timedelta(minutes=minutes))

        messages = [mail("Greenhouse <no-reply@us.greenhouse.io>", -5, "111111"),
                    mail("no-reply@greenhouse.io.evil.example", 2, "222222"),
                    mail("no-reply@notgreenhouse.io", 3, "333333"),
                    mail("Workday <noreply@myworkday.com>", 1, "444444"),
                    mail("Greenhouse <no-reply@us.greenhouse.io>", 4, "555555")]
        self.assertEqual(find_code(messages, since=ASKED), "555555")
        self.assertIsNone(find_code(messages[:3], since=ASKED))
        self.assertTrue(from_known_sender("Ashby <noreply@ashbyhq.com>"))

    def test_the_code_reader_never_talks_to_a_model(self) -> None:
        tree = ast.parse(Path(codes_module.__file__).read_text())
        imported = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertFalse({name for name in imported if any(word in name for word in ("llm", "openai", "decisions"))})


class OptionTests(unittest.TestCase):
    def test_matches_by_whole_words(self) -> None:
        cases = [
            ("Yes", ["Yes", "No", "Prefer not to say"], "Yes"),
            ("united states", ["United Kingdom", "United States of America"], "United States of America"),
            ("Yes, I am authorized to work here", ["Yes", "No"], "Yes"),
            ("not a veteran", ["I am not a protected veteran", "I am a protected veteran", "Decline"],
             "I am not a protected veteran"),
            ("Zürich", ["Zurich", "Geneva"], "Zurich"),
            ("Man", ["Manager", "Man", "Woman"], "Man"),
        ]
        for value, options, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(match_option(value, options), expected)

    def test_numbers_pick_the_range_that_contains_them(self) -> None:
        options = ["Less than 2 years", "2-4 years", "5 to 7 years", "8+ years"]
        for value, expected in ((1, "Less than 2 years"), (3, "2-4 years"), ("6", "5 to 7 years"), (12, "8+ years")):
            with self.subTest(value=value):
                self.assertEqual(match_option(value, options), expected)

    def test_ambiguity_and_no_match_give_none(self) -> None:
        cases = [("United States", ["United States of America", "United States Minor Outlying Islands"]),
                 ("No", ["Not applicable", "None"]), ("Yes", ["Yes", "Yes"]), ("", ["Yes"]), ("Yes", [])]
        for value, options in cases:
            with self.subTest(value=value, options=options):
                self.assertIsNone(match_option(value, options))


class ControlTests(TempDirTestCase):
    def test_one_run_at_a_time(self) -> None:
        lock_path = self.tmp / "run.lock"
        with RunLock(lock_path, clock=lambda: ASKED), self.assertRaises(AlreadyRunning) as caught, RunLock(lock_path):
            pass
        self.assertIn("2026-12-14T10:00:00+00:00", str(caught.exception))
        with RunLock(lock_path):
            pass

    def test_a_crashed_run_never_blocks_the_next(self) -> None:
        lock_path = self.tmp / "run.lock"
        script = ("import sys, time; sys.path.insert(0, 'src'); from assistant.plugins.jobs.control import RunLock\n"
                  f"lock = RunLock(__import__('pathlib').Path({str(lock_path)!r})).__enter__()\n"
                  "print('held', flush=True)"
                  "; time.sleep(30)")
        child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip() if child.stdout else "", "held")
            with self.assertRaises(AlreadyRunning), RunLock(lock_path):
                pass
        finally:
            child.kill()
            child.wait(5)
            if child.stdout:
                child.stdout.close()
        deadline = time.monotonic() + 5
        while True:
            try:
                with RunLock(lock_path):
                    break
            except AlreadyRunning:
                if time.monotonic() > deadline:
                    raise

    def test_pausing_and_resuming(self) -> None:
        now = [ASKED]
        pause = Pause(self.tmp / "pause.json", clock=lambda: now[0])
        self.assertIsNone(pause.paused_until())
        until = pause.pause(3)
        self.assertEqual(pause.paused_until(), until)
        now[0] += timedelta(days=3, seconds=1)
        self.assertIsNone(pause.paused_until())
        pause.pause(1)
        pause.resume()
        self.assertIsNone(pause.paused_until())
        with self.assertRaises(ValueError):
            pause.pause(0)

    def test_the_last_run_summary(self) -> None:
        path = self.tmp / "last_run.json"
        self.assertIsNone(last_run(path))
        save_last_run(path, {"found": 12, "submitted": 2, "queued": 3})
        self.assertEqual(last_run(path), {"found": 12, "submitted": 2, "queued": 3})
