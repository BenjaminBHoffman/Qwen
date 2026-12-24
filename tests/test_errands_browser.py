"""Errands in real Chromium: an imitation booking site, a scripted Claude, and the approvals queue answered live."""

from __future__ import annotations

import json
import re
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

from playwright.sync_api import sync_playwright

from assistant.core.gate import Rule as GateRule
from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.core.webagent import TOOLSET
from assistant.plugins.errands.plugin import ErrandsPlugin
from tests.helpers import TempDirTestCase
from tests.test_agent_browser import call

PAGE = b"""<!doctype html><html><head><title>Bistro</title></head><body><h1>Book a table</h1>
<form method="post" action="/book"><label for="n">Name</label><input id="n" name="name">
<label for="p">Phone</label><input id="p" name="phone"><label for="s">Party size</label><input id="s" name="party">
<button type="submit">Book table</button></form>
<form method="post" action="/pay"><button type="submit">Pay now</button></form></body></html>"""


class Bistro:
    def __enter__(self) -> Bistro:
        bistro = self
        self.posts: list[tuple[str, dict[str, list[str]]]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._send(PAGE)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                bistro.posts.append((self.path, parse_qs(self.rfile.read(length).decode())))
                self._send(b"<html><body><p>Your table is booked.</p></body></html>")

            def _send(self, body: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/"


class ErrandClaude:
    """Claude's side: reads the page, fills the form with placeholders, and presses ``button``."""

    def __init__(self, button: str, detour: str = "") -> None:
        self.button, self.detour = button, detour
        self.sent: list[str] = []
        self.turn = 0
        self.messages = types.SimpleNamespace(create=self.create)

    def create(self, **request: Any) -> Any:
        self.sent.append(json.dumps(request, default=str))
        assert request["tools"] == [TOOLSET]
        self.turn += 1
        page = next((block["content"] for message in reversed(request["messages"])
                     if isinstance(message["content"], list) for block in reversed(message["content"])
                     if isinstance(block.get("content"), str) and "[ref_" in block["content"]), "")

        def ref(label: str) -> dict[str, str]:
            found = re.search(rf'"{re.escape(label)}[^"]*".*?\[(ref_\d+)\]', page)
            assert found is not None, f"{label} isn't on the page"
            return {"type": "ref", "ref": found.group(1)}

        steps = ([[call("navigate", url=self.detour)]] if self.detour else []) + [[call("read_page")]]
        if self.turn <= len(steps):
            return self._calls(*steps[self.turn - 1])
        if self.turn == len(steps) + 1:
            return self._calls(call("form_input", target=ref("Name"), value="{{name}}"),
                               call("form_input", target=ref("Phone"), value="{{phone}}"),
                               call("form_input", target=ref("Party size"), value="2"),
                               call("left_click", target=ref(self.button)))
        done = types.SimpleNamespace(type="text", text="I booked a table for two.")
        return types.SimpleNamespace(stop_reason="end_turn", content=[done])

    @staticmethod
    def _calls(*blocks: Any) -> Any:
        return types.SimpleNamespace(stop_reason="tool_use", content=list(blocks))


class ErrandTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bistro = self.enterContext(Bistro())
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.claude: ErrandClaude | None = None
        test = self

        class Session:
            def __enter__(self) -> Any:
                return test.page

            def __exit__(self, *exc: object) -> None:
                return None

        class Plugin(ErrandsPlugin):
            def __init__(self, ctx: Any) -> None:
                super().__init__(ctx, client=types.SimpleNamespace(messages=types.SimpleNamespace(
                    create=lambda **request: test.claude.create(**request))), browser=Session)  # type: ignore

        self.home = Home(self.tmp / "home")
        init_home(self.home)
        self.home.assistant_yaml.write_text("plugins: [errands]\nnotify:\n  desktop: false\n")
        (self.home.config / "errands.yaml").write_text(
            'model: claude-opus-5-5\ndetails:\n  name: "Jordan Rivera"\n  phone: "+1 555 010 4477"\n')
        self.services = start(self.home, backends={}, builtin={"errands": Plugin}, notifier=Notifier(desktop=False))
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

    def test_a_booking_waits_for_approval_and_types_details_the_model_never_sees(self) -> None:
        self.claude = ErrandClaude("Book table")
        self.answer(True)
        reply = self.plugin.run("book a table for two tonight", site=self.bistro.url)
        self.assertEqual(reply.say, "I booked a table for two.")
        self.assertEqual(self.bistro.posts, [("/book", {"name": ["Jordan Rivera"], "phone": ["+1 555 010 4477"],
                                                         "party": ["2"]})])
        self.assertEqual(len(self.asked), 1)
        self.assertIn("press \"Book table\" on 127.0.0.1", self.asked[0])
        everything = "\n".join(self.claude.sent)
        for value in ("Jordan", "Rivera", "4477"):
            self.assertNotIn(value, everything)
        self.assertIn("{{phone}}", everything)

    def test_declining_stops_before_the_step(self) -> None:
        self.claude = ErrandClaude("Book table")
        self.answer(False)
        reply = self.plugin.run("book a table for two tonight", site=self.bistro.url)
        self.assertEqual((reply.say, self.bistro.posts), ("I stopped before that step, as you asked.", []))

    def test_buying_is_refused_without_even_asking(self) -> None:
        self.claude = ErrandClaude("Pay now")
        self.plugin.run("pay the deposit", site=self.bistro.url)
        self.assertEqual((self.bistro.posts, self.services.approvals.waiting()), ([], []))

    def test_reading_another_site_never_asks_and_acting_still_does(self) -> None:
        self.claude = ErrandClaude("Book table", detour=self.bistro.url.replace("127.0.0.1", "localhost"))
        self.answer(True)
        self.plugin.run("book a table for two tonight", site=self.bistro.url)
        self.assertEqual(len(self.asked), 1, "Q-WEB4: the detour to another site is reading, which never asks")
        self.assertTrue(self.asked[0].startswith('press "Book table" on'), self.asked)
        self.assertEqual(len(self.bistro.posts), 1, "the booking, which acts, went ahead on approval")

    def test_a_detour_asks_when_the_owners_own_rule_says_so(self) -> None:
        self.services.gate.rules.add(GateRule("web.navigate"))
        self.claude = ErrandClaude("Book table", detour=self.bistro.url.replace("127.0.0.1", "localhost"))
        self.answer(False, True)
        self.plugin.run("book a table for two tonight", site=self.bistro.url)
        self.assertIn("visit localhost", self.asked[0])
        self.assertEqual(len(self.bistro.posts), 1, "the detour was refused, and the booking went ahead on approval")
