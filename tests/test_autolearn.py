"""Automatic learning: lasting facts from the owner's own words, locally, capped, deduplicated, and forgettable."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from assistant.core.autolearn import AutoLearner
from assistant.core.llm import LLMError
from assistant.core.memory import Memory
from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.voice.assistant import Assistant
from tests.helpers import TempDirTestCase


class FakeLLM:
    def __init__(self, *answers: Any) -> None:
        self.answers, self.calls = list(answers), []

    def structured(self, models: list[str], **request: Any) -> Any:
        self.calls.append((models, request))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return request["parse"]({"facts": answer})


class AutoLearnTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.memory = Memory(self.tmp / "memory.db", self.tmp / "memory.md")
        self.now = datetime(2026, 12, 19, 10, 0)

    def learner(self, llm: FakeLLM, **options: Any) -> AutoLearner:
        return AutoLearner(llm=llm, memory=self.memory, log=None, state=self.tmp / "autolearn.json",  # type: ignore
                           clock=lambda: self.now, **options)

    def test_confident_new_facts_become_learned_memories(self) -> None:
        self.memory.add("Prefers remote roles.")
        llm = FakeLLM([{"text": "Prefers remote work roles", "confidence": 0.9},
                       {"text": "Their sister is called Ana", "confidence": 0.95},
                       {"text": "Might like jazz", "confidence": 0.4},
                       {"text": "Their API key is sk-abcdefghijklmnopqrstuvwxyz123456", "confidence": 0.99}])
        learner = self.learner(llm)
        learner.observe("my sister Ana is visiting, and I still only want remote roles", "Noted.")
        self.assertEqual([text for _id, text in learner.learn()], ["Their sister is called Ana."])
        self.assertEqual(llm.calls[0][0], ["local/qwen4"], "only the local model, with no cloud fallback")
        self.assertIn("<conversation>", llm.calls[0][1]["prompt"])
        learned = [note for note in self.memory.all() if note.text == "Their sister is called Ana."]
        self.assertEqual(learned[0].scope, "learned")

    def test_a_daily_cap_and_failures_add_nothing(self) -> None:
        facts = [{"text": text, "confidence": 0.9} for text in ("Likes hiking on weekends", "Drinks oat milk lattes",
                                                                  "Plays chess online", "Keeps a vegetable garden")]
        llm = FakeLLM(facts, LLMError("down"))
        learner = self.learner(llm, per_day=3)
        learner.observe("lots of things", "ok")
        self.assertEqual(len(learner.learn()), 3)
        learner.observe("more things", "ok")
        self.assertEqual(learner.learn(), [], "today's cap is reached")
        self.assertEqual(len(llm.calls), 1, "and the model isn't even asked")
        self.now += timedelta(days=1)
        learner.observe("more", "ok")
        self.assertEqual(learner.learn(), [], "a model failure learns nothing")

    def test_the_watcher_learns_when_enough_was_said_and_tells_the_brief(self) -> None:
        learner = self.learner(FakeLLM([{"text": "Runs every morning", "confidence": 0.9}]), batch=2)
        learner.observe("I went for my morning run", "Nice.")
        self.assertEqual(learner.watch(self.now), [], "one turn isn't enough yet")
        learner.observe("I run every morning before work", "Good habit.")
        (event,) = learner.watch(self.now)
        self.assertEqual((event.say, event.level), ("I learned that runs every morning.", "info"))


class ConversationTests(TempDirTestCase):
    def test_the_assistant_tells_the_learner_what_was_said(self) -> None:
        home = Home(self.tmp / "home")
        init_home(home)
        home.assistant_yaml.write_text("plugins: []\nnotify:\n  desktop: false\n")
        services = start(home, backends={}, notifier=Notifier(desktop=False))
        Assistant(services).handle("remember that I prefer window seats")
        self.assertEqual(len(services.autolearn._turns), 1)
        home.assistant_yaml.write_text("plugins: []\nlearning:\n  automatic: false\nnotify:\n  desktop: false\n")
        self.assertIsNone(start(home, backends={}, notifier=Notifier(desktop=False)).autolearn)
