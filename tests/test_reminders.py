"""Reminders, acknowledgments, and the approval card's side of the assistant (Q-NOTE1, Q-NOTE3): phase Q5."""

from __future__ import annotations

import threading
import time
import types

from assistant.core.announce import Announcement
from assistant.core.gate import Outbound
from assistant.core.schedules import describe
from assistant.core.taskstore import Step
from assistant.voice import app
from assistant.voice.assistant import REMIND
from tests.test_assistant import AssistantTestCase

DATE = r"\w+day, \w+ \d{1,2}"
ASK_AGAIN = "When should I remind you, and of what? For example: remind me tomorrow at 3 to call the bank."


class ReminderTests(AssistantTestCase):
    def kept(self) -> list:
        return [schedule for schedule in self.services.schedules.schedules() if not schedule.builtin]

    def test_a_reminder_is_read_back_then_kept_as_a_step_that_says_it(self) -> None:
        asked = self.first("Remind me to call the bank tomorrow at 3.")
        self.assertRegex(asked.say, rf"^Remind you on {DATE} at 3 PM: call the bank\. Should I go ahead\?$")
        self.assertEqual((self.kept(), self.brain.requests), ([], []), "nothing kept yet, and no model")
        kept = self.first("yes")
        [schedule] = self.kept()
        self.assertEqual((schedule.goal, [(step.action, dict(step.slots)) for step in schedule.steps]),
                         ("remind me to call the bank", [(REMIND, {"text": "call the bank"})]))
        self.assertEqual(schedule.title, 'the reminder "call the bank"')
        self.assertEqual(kept.say, f"Okay: I'll remind you {describe(schedule.rule)}. It's schedule {schedule.id}.")

    def test_a_recurring_reminder_says_when_it_starts(self) -> None:
        asked = self.first("set a reminder every weekday at 8 to stretch")
        self.assertRegex(asked.say, rf"^Remind you every weekday at 8 AM, starting {DATE} at 8 AM: stretch\. ")

    def test_without_a_time_or_something_to_remind_of_it_asks(self) -> None:
        for said in ("remind me to call Mom", "remind me tomorrow at 3"):
            with self.subTest(said=said):
                self.assertEqual(self.first(said).say, ASK_AGAIN)
        self.assertEqual(self.kept(), [])

    def test_the_brain_can_fill_in_the_when_and_the_what(self) -> None:
        self.brain.answers.append({"action": "remind", "slots": [{"name": "when", "value": "in 20 minutes"},
                                                                  {"name": "what", "value": "check the oven"}],
                                   "say": ""})
        asked = self.first("don't let me forget the oven in twenty minutes")
        self.assertRegex(asked.say, rf"^Remind you on {DATE} at \d{{1,2}}(:\d\d)? [AP]M: check the oven\. ")

    def test_when_its_due_the_step_says_it_as_a_reminder(self) -> None:
        announced: list[Announcement] = []
        self.services.announcer = types.SimpleNamespace(announce=announced.append)
        executor = app.make_executor(self.services, self.assistant)
        self.say("remind me in 5 minutes to check the oven")
        self.say("yes")
        [schedule] = self.kept()
        record = self.services.taskstore.add(schedule.goal, title=schedule.title, steps=list(schedule.steps))
        self.assertEqual(getattr(executor.run_one(record.id), "status", None), "done")
        self.assertEqual([(note.kind, note.say) for note in announced], [("reminder", "Reminder: check the oven.")])


class AcknowledgmentTests(AssistantTestCase):
    def test_okay_and_thanks_are_answered_at_once_without_a_model(self) -> None:
        for said, reply in (("okay", "Okay."), ("Got it.", "Okay."), ("sounds good", "Okay."),
                            ("thanks", "You're welcome."), ("Okay, thank you", "You're welcome."),
                            ("thank you so much, Qwen", "You're welcome.")):
            with self.subTest(said=said):
                self.assertEqual(self.first(said).say, reply)
        self.assertEqual(self.brain.requests, [])

    def test_okay_still_answers_a_question_first(self) -> None:
        self.say("remember that I like tea")
        self.say("forget tea")
        self.assertEqual(self.first("okay").say, "Okay, it's forgotten.")


class DecisionTests(AssistantTestCase):
    def test_what_waits_is_listed_and_decided_whatever_the_conversation_holds(self) -> None:
        approvals, store = self.services.approvals, self.services.taskstore
        answers: list[bool | None] = []
        asking = threading.Thread(target=lambda: answers.append(approvals.ask(
            Outbound("message.send", "+15550104455", "text Sam", person="Sam"), timeout=5, why="Sam is new")))
        asking.start()
        deadline = time.monotonic() + 5
        while not approvals.waiting() and time.monotonic() < deadline:
            time.sleep(0.01)
        task = store.add("telling Sam", title="telling Sam", steps=[Step("notes.add_note")])
        store.claim(task.id)
        store.hold_step(task.id, 0, "Send it to Sam?")
        self.say("quiz me")
        self.assertTrue(self.assistant.status()["answering"], "a dialog is in progress")
        self.assertEqual(self.assistant.pending(), [
            {"target": "1", "summary": "text Sam", "why": "Sam is new"},
            {"target": f"task {task.id}", "summary": "telling Sam", "why": "Send it to Sam?"},
        ])
        self.assertEqual(self.assistant.decide("1", True).say, "Approved: text Sam.")
        asking.join(5)
        self.assertEqual(answers, [True])
        self.assertEqual(self.assistant.decide(f"Task  {task.id}", False).say, "Okay, I stopped it.")
        self.assertEqual(getattr(store.get(task.id), "status", None), "cancelled")
        self.assertTrue(self.assistant.status()["answering"], "the dialog never saw any of it")
        self.assertEqual(self.assistant.decide("everything", True).say,
                         "That isn't something waiting for your approval.")
        self.assertEqual(self.assistant.pending(), [])
