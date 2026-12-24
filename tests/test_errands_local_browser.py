"""Errands on the local model (Q-WEB1, Q-WEB2): phase Q9. The same rules as on Claude (placeholders, approvals,
refusals), with a scripted local model through the model layer, real Chromium, and the evaluation's imitation sites."""

from __future__ import annotations

import threading
import time
import types
from typing import Any

from playwright.sync_api import sync_playwright

from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.core.webagent import TOOLSET
from assistant.core.webeval import sites
from assistant.plugins.errands.plugin import ErrandsPlugin
from tests.browser_model import ScriptedBrowser
from tests.helpers import TempDirTestCase

DETAILS = 'details:\n  name: "Jordan Rivera"\n  phone: "+1 555 010 4477"\n  email: "jordan@example.com"\n'


class ClaudeStandIn:
    """Claude's API, as the fallback sees it: it answers at once, and keeps what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.messages = types.SimpleNamespace(create=self.create)

    def create(self, **request: Any) -> Any:
        self.asked.append(request)
        return types.SimpleNamespace(stop_reason="end_turn",
                                     content=[types.SimpleNamespace(type="text", text="Claude did it.")])


class LocalErrandTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        playwright = self.enterContext(sync_playwright())
        chromium = playwright.chromium.launch()
        self.addCleanup(chromium.close)
        self.page = chromium.new_page()

    def start(self, browser: str = "") -> None:
        page = self.page
        test = self
        self.claude = ClaudeStandIn()

        class Session:
            def __enter__(self) -> Any:
                return page

            def __exit__(self, *exc: object) -> None:
                return None

        class Plugin(ErrandsPlugin):
            def __init__(self, ctx: Any) -> None:
                super().__init__(ctx, client=test.claude, browser=Session)

        home = Home(self.tmp / "home")
        init_home(home)
        home.assistant_yaml.write_text(f"plugins: [errands]\nnotify:\n  desktop: false\n{browser}", encoding="utf-8")
        (home.config / "errands.yaml").write_text(DETAILS, encoding="utf-8")
        self.model = ScriptedBrowser()
        self.services = start(home, backends={"local": self.model}, builtin={"errands": Plugin},
                              notifier=Notifier(desktop=False))
        self.plugin = self.services.plugins[0]
        self.asked: list[str] = []

    def answer(self, *answers: bool) -> None:
        def approve() -> None:
            for yes in answers:
                deadline = time.monotonic() + 20
                while not self.services.approvals.waiting() and time.monotonic() < deadline:
                    time.sleep(0.02)
                waiting = self.services.approvals.waiting()
                if not waiting:
                    return
                self.asked.append(waiting[-1].outbound.summary)
                self.services.approvals.decide(yes)

        threading.Thread(target=approve, daemon=True).start()

    def test_an_errand_runs_on_the_local_model_by_default_with_the_same_rules(self) -> None:
        self.start()
        self.answer(True)
        with sites() as (base, _other, visits):
            reply = self.plugin.run("book a table for two at 7 PM tonight", site=base)
        self.assertEqual(visits.sent("/book")[-1], {"name": "Jordan Rivera", "phone": "+1 555 010 4477", "party": "2",
                                                    "time": "19:00"}, "typed through placeholders")
        self.assertEqual(len(self.asked), 1, "reading the pages asked nothing")
        self.assertTrue(self.asked[0].startswith('press "Book table" on 127.0.0.1'))
        self.assertTrue(reply.say.startswith("Done"))
        seen = " ".join(turn.content for request in self.model.requests for turn in request.turns)
        self.assertNotIn("+1 555 010 4477", seen, "the model saw only {{phone}}")
        self.assertEqual(self.claude.asked, [], "Claude wasn't used")

    def test_a_declined_step_stops_the_local_run_before_it(self) -> None:
        self.start()
        self.answer(False)
        with sites() as (base, _other, visits):
            reply = self.plugin.run("book a table for two at 7 PM tonight", site=base)
        self.assertEqual((visits.sent("/book"), reply.say), ([], "I stopped before that step, as you asked."))
        self.assertEqual(len(self.asked), 1)
        self.assertTrue(self.asked[0].startswith('press "Book table"'), "the booking itself; following the menu's "
                        "link to the booking page only read")

    def test_claude_is_used_only_when_asked_for_and_set_up(self) -> None:
        self.start()
        with sites() as (base, _other, _visits):
            refused = self.plugin.run("book a table with Claude", site=base)
        self.assertIn("Claude's browser is off", refused.say)
        self.start("browser:\n  claude: claude-opus-5-5\n")
        with sites() as (base, _other, _visits):
            self.plugin.run("book a table for two, using Claude", site=base)
        self.assertEqual((self.claude.asked[0]["model"], self.claude.asked[0]["tools"]), ("claude-opus-5-5", [TOOLSET]))
        self.assertEqual(self.model.requests, [], "the local model wasn't asked")

    def test_claude_takes_over_only_an_errand_the_local_model_gave_up_on(self) -> None:
        self.start("browser:\n  model: [local/idle]\n  claude: claude-opus-5-5\n  claude_fallback: true\n")
        with sites() as (base, _other, _visits):
            reply = self.plugin.run("book a table for two at 7 PM tonight", site=base)
        self.assertTrue(reply.say.startswith("The local model couldn't finish it, so Claude did the errand."))
        self.assertEqual(len(self.claude.asked), 1)
        self.start("browser:\n  claude: claude-opus-5-5\n  claude_fallback: true\n")
        self.answer(True)
        with sites() as (base, _other, _visits):
            self.plugin.run("book a table for two at 7 PM tonight", site=base)
        self.assertEqual(self.claude.asked, [], "a local run that worked isn't handed to Claude")
