"""The gatekeeper (allow, ask, or deny every outbound action), approvals for background work, and through()."""

from __future__ import annotations

import threading
import time
import unittest
from datetime import date

from assistant.core.actionlog import ActionLog
from assistant.core.gate import Approvals, Gatekeeper, Outbound, OutboundFailed, through
from assistant.core.notify import Notifier
from assistant.core.plugin import Confirm, Reply
from assistant.core.services import start
from assistant.core.settings import GateSection, Home, init_home
from assistant.voice.assistant import Assistant
from tests.helpers import TempDirTestCase


class GatekeeperTests(TempDirTestCase):
    def gate(self, **policy: object) -> Gatekeeper:
        self.log = ActionLog(self.tmp / "actions.jsonl")
        return Gatekeeper(GateSection(**policy), self.tmp / "gate.json", self.log, today=lambda: date(2026, 12, 19))

    def test_deny_blocked_hosts_limits_and_ask(self) -> None:
        gate = self.gate(daily={"email.send": 2}, blocked_hosts=["evil.example"])
        self.assertIn("buying things is off", gate.check(Outbound("web.purchase", "https://shop.example/pay",
                                                                  "buy")).reason)
        self.assertFalse(gate.check(Outbound("web.navigate", "https://login.evil.example/", "visit")).allowed)
        mail = Outbound("email.send", "sam@example.com", "email Sam")
        self.assertEqual((gate.check(mail).allowed, gate.check(mail).ask), (True, True))
        gate.done(mail)
        gate.done(mail)
        self.assertIn("today's limit of 2", gate.check(mail).reason)
        later = Gatekeeper(GateSection(daily={"email.send": 2}), self.tmp / "gate.json",
                           today=lambda: date(2026, 12, 20))
        self.assertTrue(later.check(mail).allowed, "the count resets the next day")
        logged = (self.tmp / "actions.jsonl").read_text()
        self.assertIn("example.com", logged)
        self.assertNotIn("sam@", logged, "the log names the domain, never the address")

    def test_through_confirms_counts_only_success_and_reports_failures(self) -> None:
        gate = self.gate(daily={"message.send": 5}, ask=["message.send"])
        sent: list[str] = []
        text = Outbound("message.send", "+15550102233", "text Mom")
        asked = through(gate, text, "Text Mom?", lambda: sent.append("ok") or Reply("Sent."))
        assert isinstance(asked, Confirm)
        self.assertEqual((asked.question, sent), ("Text Mom?", []), "the owner's rule asks, and nothing goes out first")
        self.assertEqual(asked.run(), Reply("Sent."))

        def broken() -> Reply:
            raise OutboundFailed("Messages refused to send.")

        failed = through(gate, text, "Text Mom?", broken)
        assert isinstance(failed, Confirm)
        self.assertEqual(failed.run(), Reply("Messages refused to send."))
        self.assertEqual(gate._count("message.send"), 1, "only the send that worked counts")
        denied = through(self.gate(deny=["message.send"]), text, "Text Mom?", lambda: Reply("never"))
        assert isinstance(denied, Reply)
        self.assertIn("sending messages is off", denied.say)


class ApprovalTests(unittest.TestCase):
    def test_background_work_waits_for_an_answer_and_no_answer_means_no(self) -> None:
        told: list[str] = []
        approvals = Approvals(lambda say, show, **_: told.append(say), timeout=5)
        outcome: list[bool] = []
        worker = threading.Thread(target=lambda: outcome.append(approvals.ask(Outbound("web.submit", "x", "book"))))
        worker.start()
        while not approvals.waiting():
            time.sleep(0.01)
        self.assertIn("1 thing waiting", approvals.describe().say)
        self.assertEqual(approvals.decide(True).say, "Approved: book.")
        worker.join(5)
        self.assertEqual(outcome, [True])
        self.assertIn("I need your approval: book", told[0])
        self.assertFalse(approvals.ask(Outbound("web.submit", "x", "book"), timeout=0.05))
        self.assertEqual(approvals.decide(False).say, "Nothing is waiting for your approval.")

    def test_each_approval_is_decided_exactly_once(self) -> None:
        approvals = Approvals(timeout=5)
        outcome: list[bool] = []
        worker = threading.Thread(target=lambda: outcome.append(approvals.ask(Outbound("web.navigate", "x", "visit"))))
        worker.start()
        while not approvals.waiting():
            time.sleep(0.01)
        approvals.decide(False)
        self.assertEqual(approvals.waiting(), [], "a decided approval leaves the queue at once")
        self.assertEqual(approvals.decide(True).say, "Nothing is waiting for your approval.")
        worker.join(5)
        self.assertEqual(outcome, [False], "a second answer can't overturn the first")


class ApprovalCommandTests(TempDirTestCase):
    def test_the_owner_approves_and_declines_by_voice(self) -> None:
        home = Home(self.tmp / "home")
        init_home(home)
        home.assistant_yaml.write_text("plugins: []\nnotify:\n  desktop: false\n")
        services = start(home, backends={}, notifier=Notifier(desktop=False))
        assistant = Assistant(services)
        results: list[bool] = []
        for answer in ("approve", "decline 2"):
            worker = threading.Thread(target=lambda: results.append(
                services.approvals.ask(Outbound("web.submit", "x", "book a table"))))
            worker.start()
            while not services.approvals.waiting():
                time.sleep(0.01)
            self.assertIn("waiting for your approval", assistant.handle("what's waiting")[0].say)
            assistant.handle(answer)
            worker.join(5)
        self.assertEqual(results, [True, False])
