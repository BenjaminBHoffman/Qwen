"""Schedules and deferral (Q-SCHED1, Q-SCHED2, Q-CONV3, Q-CONV5): phase Q4b."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import types
import unittest
from datetime import datetime, timedelta
from typing import Any
from unittest import mock

from assistant.cli import main
from assistant.core.executor import Executor
from assistant.core.launchd import retired_agents
from assistant.core.lifecycle import Lifecycle
from assistant.core.plugin import Action, Confirm, Reply
from assistant.core.schedules import Rule, Schedules, describe, next_after, parse_rule, split_when, spoken
from assistant.core.services import start
from assistant.core.settings import Home
from assistant.core.taskstore import Step, TaskStore
from assistant.core.when import parse_when
from assistant.voice import app
from tests.helpers import TempDirTestCase
from tests.test_assistant import AssistantTestCase
from tests.test_cli import QUIET
from tests.test_lifecycle import Clock, Stub

MONDAY = datetime(2026, 12, 21, 9, 30).astimezone()


class Now:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **delta: float) -> None:
        self.moment += timedelta(**delta)


class ParseTests(unittest.TestCase):
    def heard(self, said: str) -> tuple[str, str] | None:
        rule = parse_rule(said, MONDAY)
        upcoming = next_after(rule, MONDAY) if rule else None
        return (describe(rule), spoken(upcoming)) if rule and upcoming else None

    def test_recurring_and_one_off_times_as_people_say_them(self) -> None:
        for said, expected in (
            ("every weekday at 8", ("every weekday at 8 AM", "Tuesday, December 22 at 8 AM")),
            ("every day at 10, 2 pm and 6 pm",
             ("every day at 10 AM, 2 PM, and 6 PM", "Monday, December 21 at 10 AM")),
            ("every Monday and Thursday at 6:30pm",
             ("every Monday and Thursday at 6:30 PM", "Monday, December 21 at 6:30 PM")),
            ("every morning at 7", ("every day at 7 AM", "Tuesday, December 22 at 7 AM")),
            ("every night", ("every day at 9 PM", "Monday, December 21 at 9 PM")),
            ("every weekend at 10am", ("every weekend at 10 AM", "Saturday, December 26 at 10 AM")),
            ("the first of each month", ("on the 1st of every month at 9 AM", "Friday, January 1 at 9 AM")),
            ("on the 15th of every month at noon",
             ("on the 15th of every month at noon", "Friday, January 15 at noon")),
            ("mondays", ("every Monday at 9 AM", "Monday, December 28 at 9 AM")),
            ("tomorrow at 3pm", ("on Tuesday, December 22 at 3 PM", "Tuesday, December 22 at 3 PM")),
            ("in 2 hours", ("on Monday, December 21 at 11:30 AM", "Monday, December 21 at 11:30 AM")),
        ):
            with self.subTest(said=said):
                self.assertEqual(self.heard(said), expected)

    def test_tonight_and_a_bare_time_mean_what_people_mean(self) -> None:
        """Found building reminders (Q5): "tonight" meant 9 AM, "tonight at 9" too, and "at 3" alone wasn't
        understood, so "remind me at 3 to call the bank" couldn't be set."""
        for said, expected in (
            ("tonight", ("on Monday, December 21 at 9 PM", "Monday, December 21 at 9 PM")),
            ("tonight at 9", ("on Monday, December 21 at 9 PM", "Monday, December 21 at 9 PM")),
            ("tonight at 10:30", ("on Monday, December 21 at 10:30 PM", "Monday, December 21 at 10:30 PM")),
            ("at 3", ("on Monday, December 21 at 3 PM", "Monday, December 21 at 3 PM")),
            ("at 8", ("on Tuesday, December 22 at 8 AM", "Tuesday, December 22 at 8 AM")),
            ("this evening", ("on Monday, December 21 at 6 PM", "Monday, December 21 at 6 PM")),
        ):
            with self.subTest(said=said):
                self.assertEqual(self.heard(said), expected)

    def test_a_reminders_time_is_found_wherever_its_said(self) -> None:
        for said, when, what in (
            ("tomorrow at 3 to call the bank", "on Tuesday, December 22 at 3 PM", "call the bank"),
            ("to call the bank tomorrow at 3.", "on Tuesday, December 22 at 3 PM", "call the bank"),
            ("to call the bank tomorrow to ask about the loan", "on Tuesday, December 22 at 9 AM",
             "call the bank to ask about the loan"),
            ("to take my pills every morning", "every day at 8 AM", "take my pills"),
            ("every weekday at 8 to stretch", "every weekday at 8 AM", "stretch"),
            ("to call Mom on Friday at noon", "on Friday, December 25 at noon", "call Mom"),
            ("to put the cake in the oven at 5", "on Monday, December 21 at 5 PM", "put the cake in the oven"),
            ("to check the oven in 20 minutes", "on Monday, December 21 at 9:50 AM", "check the oven"),
            ("for 3 tomorrow to call the bank", "on Tuesday, December 22 at 3 PM", "call the bank"),
            ("tonight to take out the trash", "on Monday, December 21 at 9 PM", "take out the trash"),
            ("on monday to prepare for the tuesday meeting at 9", "on Monday, December 28 at 9 AM",
             "prepare for the tuesday meeting at 9"),
            ("to pay rent on the 1st of every month", "on the 1st of every month at 9 AM", "pay rent"),
        ):
            with self.subTest(said=said):
                found = split_when(said, MONDAY)
                self.assertEqual((describe(found[0]), found[2]) if found else None, (when, what))
        for said in ("to call Mom", "tomorrow at 3", ""):
            with self.subTest(said=said):
                self.assertIsNone(split_when(said, MONDAY), "no time, or nothing to be reminded of")

    def test_a_calendar_time_tonight_is_in_the_evening(self) -> None:
        start, _end = parse_when("dinner tonight at 9", MONDAY) or (None, None)
        self.assertEqual(getattr(start, "hour", None), 21)
        start, _end = parse_when("dinner tonight", MONDAY) or (None, None)
        self.assertEqual(getattr(start, "hour", None), 21, "not 9 in the morning")

    def test_what_isnt_understood_is_refused_not_guessed(self) -> None:
        for said in ("every blue moon", "every day at 25", "sometime soon", "every week", ""):
            with self.subTest(said=said):
                self.assertIsNone(parse_rule(said, MONDAY))

    def test_a_month_without_the_day_skips_to_one_that_has_it(self) -> None:
        rule = Rule("monthly", ((9, 0),), (31,))
        upcoming = next_after(rule, datetime(2027, 1, 31, 10, 0).astimezone())
        self.assertEqual(getattr(upcoming, "month", None), 3, "February has no 31st")

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
    def test_8_am_stays_8_am_across_daylight_saving(self) -> None:
        try:
            with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
                time.tzset()
                rule = Rule("daily", ((8, 0),))
                saturday = next_after(rule, datetime(2027, 3, 12, 9, 0).astimezone())
                sunday = next_after(rule, datetime(2027, 3, 13, 9, 0).astimezone())
                assert saturday is not None and sunday is not None
                self.assertEqual((saturday.astimezone().hour, sunday.astimezone().hour), (8, 8))
                self.assertEqual(sunday - saturday, timedelta(hours=23), "the clocks went forward that night")
        finally:
            time.tzset()


class SchedulerTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = Now(MONDAY)
        self.tasks = TaskStore(self.tmp / "tasks.db")
        self.schedules = Schedules(self.tmp / "tasks.db", self.tasks, clock=self.now)

    def test_a_due_schedule_queues_one_task_and_moves_on(self) -> None:
        made = self.schedules.add("researching the news", Rule("daily", ((10, 0),)), "every day at 10",
                                  goal="research the news")
        self.assertEqual(made.next_run, datetime(2026, 12, 21, 10, 0).astimezone().isoformat(timespec="seconds"))
        self.now.advance(minutes=29)
        self.assertEqual(self.schedules.tick(), [])
        self.now.advance(minutes=1)
        [queued] = self.schedules.tick()
        self.assertEqual((queued.goal, queued.source, queued.late, queued.planned), ("research the news", "schedule:1",
                                                                                     "", False))
        self.assertEqual(self.schedules.tick(), [], "once per run")
        self.assertTrue(str(getattr(self.schedules.get(made.id), "next_run", "")).startswith("2026-12-22T10:00"))

    def test_missed_runs_run_once_late_and_the_rest_are_skipped(self) -> None:
        made = self.schedules.add("the job run", Rule("daily", ((10, 0),)), "every day at 10",
                                  steps=[Step("jobs.apply", {"count": "10"})])
        self.now.moment = datetime(2026, 12, 24, 12, 0).astimezone()
        queued = self.schedules.tick()
        self.assertEqual(len(queued), 1, "three missed days make one run, not three")
        self.assertEqual((queued[0].late[:16], queued[0].steps[0].action), ("2026-12-21T10:00", "jobs.apply"))
        self.assertTrue(str(getattr(self.schedules.get(made.id), "next_run", "")).startswith("2026-12-25T10:00"))

    def test_a_one_off_ends_after_its_run_and_built_ins_are_made_once(self) -> None:
        once = self.schedules.add("calling the dentist", Rule("once", ((15, 0),), on="2026-12-22"),
                                  "tomorrow at 3pm", goal="remind me to call the dentist")
        self.now.moment = datetime(2026, 12, 22, 15, 1).astimezone()
        self.assertEqual(len(self.schedules.tick()), 1)
        ended = self.schedules.get(once.id)
        self.assertEqual((getattr(ended, "enabled", True), getattr(ended, "next_run", "x")), (False, None))
        brief = self.schedules.ensure_builtin("brief", "the morning brief", Rule("daily", ((8, 30),)), "8:30", [])
        assert brief is not None
        self.assertIsNone(self.schedules.ensure_builtin("brief", "again", Rule("daily", ((8, 30),)), "8:30", []))
        self.schedules.cancel(brief.id)
        self.assertIsNone(self.schedules.ensure_builtin("brief", "again", Rule("daily", ((8, 30),)), "8:30", []),
                          "cancelled stays cancelled")
        resumed = self.schedules.resume(brief.id)
        self.assertTrue(getattr(resumed, "enabled", False))

    def test_a_task_store_from_before_gains_the_new_columns(self) -> None:
        old = self.tmp / "old.db"
        with sqlite3.connect(old) as db:
            columns = ("id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, goal TEXT NOT NULL, source TEXT NOT "
                       "NULL, status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, planned INTEGER NOT NULL "
                       "DEFAULT 0, checkpoint INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT -1, "
                       "requested TEXT NOT NULL DEFAULT '', question TEXT NOT NULL DEFAULT '', note TEXT NOT NULL "
                       "DEFAULT '', say TEXT NOT NULL DEFAULT '', show TEXT NOT NULL DEFAULT '', created TEXT NOT "
                       "NULL, updated TEXT NOT NULL")
            db.execute(f"CREATE TABLE tasks ({columns})")
            db.execute("INSERT INTO tasks (title, goal, source, status, created, updated) VALUES "
                       "('a', 'a', 'voice', 'queued', 'now', 'now')")
        db.close()
        record = TaskStore(old).get(1)
        self.assertEqual((getattr(record, "late", None), getattr(record, "deferred", None)), ("", False))


class ExecutorTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = TaskStore(self.tmp / "tasks.db")
        self.heard: list[tuple[str, str]] = []
        self.talking = False

    def executor(self) -> Executor:
        actions = {"weather.today": Action("today", "Say today's weather", lambda _slots: Reply("Rain at 4.", "Rain."))}
        return Executor(self.store, lambda: actions, planner=lambda _goal: None,
                        announce=lambda say, show, **_: self.heard.append((say, show)), talking=lambda: self.talking)

    def test_a_one_step_task_reports_its_answer_and_a_late_one_says_so(self) -> None:
        executor = self.executor()
        executor.run_one(self.store.add("weather", steps=[Step("weather.today")]).id)
        self.assertEqual(self.heard[-1], ("Rain at 4.", "Rain."))
        late = self.store.add("weather", steps=[Step("weather.today")],
                              late=datetime(2026, 12, 22, 8, 0).astimezone().isoformat(timespec="seconds"))
        executor.run_one(late.id)
        self.assertEqual(self.heard[-1][0], "Rain at 4. (I ran this late: it was due Tuesday, December 22 at 8 AM.)")

    def test_work_asked_for_in_a_conversation_waits_for_it_to_end(self) -> None:
        held = self.store.add("weather", steps=[Step("weather.today")], deferred=True)
        free = self.store.add("weather", steps=[Step("weather.today")])
        self.talking = True
        executor = self.executor()
        for thread in executor.kick():
            thread.join(5)
        self.assertEqual([getattr(self.store.get(task), "status", None) for task in (held.id, free.id)],
                         ["queued", "done"], "scheduled and started-now work isn't held")
        self.talking = False
        for thread in executor.kick():
            thread.join(5)
        self.assertEqual(getattr(self.store.get(held.id), "status", None), "done")
        another = self.store.add("weather", steps=[Step("weather.today")], deferred=True)
        self.assertFalse(self.store.start_now(another.id).deferred)


class YieldTests(unittest.TestCase):
    def test_background_model_calls_wait_while_the_owner_talks(self) -> None:
        clock = Clock()
        life = Lifecycle(resources={"local": Stub("local")}, clock=clock, yield_poll=0.01)
        life.interaction("the Mac")
        self.assertTrue(life.talking())
        entered = threading.Event()

        def background() -> None:
            with life.work("a report", heavy=False), life.hold("local"):
                entered.set()

        thread = threading.Thread(target=background)
        thread.start()
        self.assertFalse(entered.wait(0.3), "it waits while the owner talks")
        with life.hold("local"):
            pass
        clock.advance(9)
        self.assertTrue(entered.wait(5), "it goes ahead after")
        thread.join(5)
        life.talk_for(3)
        self.assertTrue(life.talking(), "Qwen's own reply counts as the turn")
        clock.advance(12)
        self.assertFalse(life.talking())

    def test_it_never_waits_longer_than_its_limit(self) -> None:
        life = Lifecycle(resources={"local": Stub("local")}, clock=Clock(), yield_most=0.0)
        life.interaction("the Mac")
        with life.work("a report", heavy=False), life.hold("local"):
            pass


class BrainTests(AssistantTestCase):
    def run_action(self, name: str, **slots: str) -> Any:
        action = next(action for _owner, _plugin, action in self.assistant._actions if action.id == name)
        return action.run(slots)

    def test_schedules_are_confirmed_with_the_next_run_then_kept(self) -> None:
        asked = self.run_action("schedule", when="every weekday at 8", what="research the news")
        assert isinstance(asked, Confirm)
        self.assertTrue(asked.question.startswith("Every weekday at 8 AM, starting "))
        self.assertEqual(self.services.schedules.schedules(), [], "nothing is kept before the yes")
        done = asked.run()
        self.assertIn("It's schedule 1.", getattr(done, "say", ""))
        self.assertIn("There is 1 schedule. Next is research the news,", self.first("what's scheduled").say)
        self.assertEqual(self.first("cancel schedule 1").say, "Schedule 1 is cancelled.")
        self.assertIn("Schedule 1 is back on; next ", self.first("resume schedule 1").say)
        self.assertIn("didn't understand \"whenever\"", self.run_action("schedule", when="whenever", what="x").say)

    def test_work_asked_for_in_a_conversation_is_queued_until_it_ends(self) -> None:
        self.services.lifecycle = Lifecycle(clock=Clock())
        self.services.lifecycle.interaction("the Mac")
        self.services.executor = types.SimpleNamespace(kick=lambda: [])
        held = self.run_action("task", goal="research espresso machines")
        self.assertIn("to start once we're done talking", held.say)
        self.assertTrue(getattr(self.services.taskstore.get(1), "deferred", False))
        now = self.run_action("task", goal="research espresso machines right away")
        self.assertIn("I'll work on that as task 2", now.say)
        self.assertEqual(self.first("start task 1 now").say, "Starting task 1 now.")
        self.assertFalse(getattr(self.services.taskstore.get(1), "deferred", True))


class AppAndCommandTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        main(["--home", str(self.home.root), "init"], out=lambda _line: None)
        self.home.assistant_yaml.write_text(QUIET)

    def run_cli(self, *args: str) -> tuple[int, str]:
        lines: list[str] = []
        code = main(["--home", str(self.home.root), *args], out=lines.append)
        return code, "\n".join(lines)

    def test_the_morning_brief_is_a_built_in_schedule_and_delivers_itself(self) -> None:
        services = start(self.home)
        assistant = app.make_assistant(services, None)
        executor = app.make_executor(services, assistant)
        [brief] = services.schedules.schedules()
        self.assertEqual((brief.title, describe(brief.rule), brief.builtin), ("the morning brief",
                                                                             "every day at 8:30 AM", "brief"))
        record = services.taskstore.add("the morning brief", steps=list(brief.steps))
        self.assertEqual(getattr(executor.run_one(record.id), "status", None), "done")
        self.assertTrue(list(self.home.briefs.glob("*.md")), "saved like the brief command saves it")
        code, text = self.run_cli("schedules")
        self.assertEqual(code, 0)
        self.assertIn("the morning brief: every day at 8:30 AM; next ", text)
        self.assertEqual(self.run_cli("schedules", "cancel", str(brief.id)), (0, f"Schedule {brief.id} is off."))
        self.assertEqual(self.run_cli("schedules", "cancel"),
                         (1, "Say which schedule, for example `assistant schedules cancel 2`."))

    def test_the_old_job_and_brief_agents_are_named_for_removal(self) -> None:
        agents = self.tmp / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        self.assertEqual(retired_agents(agents), "")
        (agents / "com.assistant.jobs.plist").write_text("old")
        note = retired_agents(agents)
        self.assertIn("launchctl bootout gui/$(id -u)/com.assistant.jobs", note)
        self.assertNotIn("com.assistant.brief", note)
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertIn("✗ schedules: com.assistant.jobs aren't needed any more", self.run_cli("doctor")[1])


if __name__ == "__main__":
    unittest.main()
