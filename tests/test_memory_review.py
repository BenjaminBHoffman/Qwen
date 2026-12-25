"""Learning while idle: the turns for Qwen are kept, and a daily review notes what lasts (decision 31)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome

from qwenbot.memory_review import DAILY, Journal, Review
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.rules import Facts
from qwenbot.server.core import Core
from qwenbot.util.procs import Done


class Brain:
    def __init__(self, answer: str) -> None:
        self.answer, self.asked = answer, []

    def chat(self, role, messages, **options):
        self.asked.append((role, messages))
        return SimpleNamespace(content=self.answer)


class ReviewTests(TempHome):
    def setUp(self):
        super().setUp()
        self.now = [1_798_000_000.0]
        self.journal = Journal(self.home.data / "conversations", clock=lambda: self.now[0])
        self.facts = Facts(self.home.memory_file)

    def review(self, answer: str) -> tuple[Review, Brain]:
        brain = Brain(answer)
        return Review(self.journal, self.facts, brain, self.home.data / "memory-review.json",
                      clock=lambda: self.now[0]), brain

    def test_what_lasts_is_noticed_once_a_day_and_kept_marked(self):
        self.facts.add("I live in Kennett Square.")
        self.journal.add("Qwen, what's the Eagles score?", "ESPN has the Eagles up 21 to 17.")
        review, brain = self.review('```json\n{"remember": ["The owner follows the Philadelphia Eagles closely.", '
                                    '"ok", "I live in Kennett Square."]}\n```')
        self.assertTrue(review.due())
        self.assertEqual(review.run(), ["The owner follows the Philadelphia Eagles closely."])
        self.assertIn("The owner follows the Philadelphia Eagles closely. (noticed)", self.facts.list())
        self.assertEqual(len(self.facts.list()), 2)  # what was known, and the one new thing
        self.assertIn("- I live in Kennett Square.", brain.asked[0][1][1]["content"])
        self.now[0] += 60
        self.journal.add("Qwen, and tomorrow?", "Sunny.")
        self.assertFalse(review.due())  # not again within the day
        self.now[0] += DAILY + 1
        self.assertTrue(review.due())

    def test_nothing_new_or_a_muddled_answer_changes_nothing(self):
        review, _ = self.review("I couldn't find anything.")
        self.assertFalse(review.due())  # no turns yet
        self.journal.add("Qwen, hi.", "Hi.")
        self.assertEqual(review.run(), [])
        self.assertEqual(self.facts.list(), [])

    def test_old_days_are_deleted(self):
        self.journal.add("Qwen, hi.", "Hi.")
        self.now[0] += 31 * 86400
        self.journal.add("Qwen, hello.", "Hello.")
        self.journal.prune()
        self.assertEqual(len(list((self.home.data / "conversations").glob("*.jsonl"))), 1)


class JournalFromTheBrainTests(TempHome):
    def test_turns_for_qwen_are_kept_and_silent_ones_are_not(self):
        core = Core(self.home, client=FakeClient({"brain": ["It's noon.", "<silent>"]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        list(core.brain.converse_stream("Qwen, what time is it?"))
        list(core.brain.converse_stream("put it on the table", follow_up=True))
        turns = core.journal.since(0)
        self.assertEqual([(t["said"], t["replied"]) for t in turns], [("Qwen, what time is it?", "It's noon.")])
        core.facts.add("The owner follows the Eagles. (noticed)")
        self.assertIn("What you know about the owner (told, or noticed in past conversations):", core.brain._data())
