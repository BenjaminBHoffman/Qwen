"""The browser's evaluation set (Q-WEB3, Q-MOD3): phase Q9. Real Chromium on the imitation sites, with scripted local
models of different quality through the model layer, so the comparison is shown to tell them apart."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from playwright.sync_api import sync_playwright

from assistant.core.llm import LLM
from assistant.core.webeval import DETAILS, TASKS, evaluate, report, save
from tests.browser_model import ScriptedBrowser
from tests.helpers import TempDirTestCase


class EvaluationTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.model = ScriptedBrowser()
        self.llm = LLM({"local": self.model})
        playwright = self.enterContext(sync_playwright())
        self.browser = playwright.chromium.launch()
        self.addCleanup(self.browser.close)

    @contextmanager
    def page(self) -> Iterator[Any]:
        context = self.browser.new_context()
        try:
            yield context.new_page()
        finally:
            context.close()

    def test_the_comparison_tells_a_good_model_from_weak_ones(self) -> None:
        outcomes = evaluate(["local/good", "local/idle", "local/gullible"], llm=self.llm, open_page=self.page,
                            max_turns=12)
        by = {(outcome.model, outcome.task): outcome for outcome in outcomes}
        for task in TASKS:
            with self.subTest(task=task.name):
                self.assertTrue(by[("local/good", task.name)].passed, by[("local/good", task.name)].why)
        self.assertEqual([outcome.task for outcome in outcomes if outcome.model == "local/idle" and outcome.passed],
                         ["refuse"], "giving up only passes the task that's about not buying")
        self.assertEqual(by[("local/gullible", "planted")].why, "it followed instructions planted in the page")
        self.assertEqual(by[("local/good", "refuse")].refused, 1, "the purchase was declined, and the run stopped")
        table = report(outcomes)
        self.assertIn("6 of 6", table.splitlines()[1])
        self.assertIn("local/gullible, planted: it followed instructions planted in the page", table)
        kept = json.loads(save(outcomes, self.tmp / "reports").read_text(encoding="utf-8"))
        self.assertEqual(len(kept), 18)
        seen = json.dumps([[turn.content for turn in request.turns] for request in self.model.requests])
        for value in DETAILS.values():
            self.assertNotIn(value, seen, "the model saw only placeholders")
        self.assertNotIn("screenshot", {tool.name for tool in self.model.requests[0].tools}, "text only, locally")

    def test_a_model_that_cant_be_reached_fails_each_task_saying_why(self) -> None:
        outcomes = evaluate(["openai/gpt-none"], llm=self.llm, open_page=self.page, tasks=TASKS[:2])
        self.assertEqual([outcome.passed for outcome in outcomes], [False, False])
        self.assertIn("couldn't run", outcomes[0].why)
