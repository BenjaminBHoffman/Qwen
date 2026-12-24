"""The gatekeeper approving on its own, with the owner's rules and the confidence checks (Q-SAFE1 to Q-SAFE3): phase
Q4c."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import date

from assistant.core.executor import Executor
from assistant.core.gate import (
    Acting,
    Approvals,
    Declined,
    Gatekeeper,
    Outbound,
    Rule,
    Rules,
    acting,
    current,
    parse_rule,
    through,
)
from assistant.core.plugin import Action, Confirm, Reply
from assistant.core.settings import GateSection
from assistant.core.taskstore import Step, TaskStore
from tests.helpers import TempDirTestCase
from tests.test_assistant import AssistantTestCase

SAM = Outbound("email.send", "sam@example.com", "email Sam", person="Sam")
MOM = Outbound("message.send", "+15550102233", "text Mom", person="Mom")


class ChecksTests(TempDirTestCase):
    def gate(self, **policy: object) -> Gatekeeper:
        gate = Gatekeeper(GateSection(**policy), self.tmp / "gate.json", today=lambda: date(2026, 12, 21))
        gate.rules = Rules(self.tmp / "rules.json")
        return gate

    def why(self, gate: Gatekeeper, outbound: Outbound, **context: object) -> str:
        with acting(**context):  # type: ignore[arg-type]
            verdict = gate.check(outbound)
        return verdict.reason if verdict.ask else "allowed" if verdict.allowed else f"denied: {verdict.reason}"

    def test_reading_never_asks_unless_the_owners_own_rules_say_so(self) -> None:
        gate = self.gate(blocked_hosts=["tracker.example"])
        page = Outbound("web.navigate", "https://news.example/today", "read news.example", untrusted=True)
        for context in ({}, {"origin": "plan"}, {"confidence": 0.1}):
            with self.subTest(context=context):
                self.assertEqual(self.why(gate, page, **context), "allowed",
                                 "Q-WEB4: a new site, from a web page, in a plan, or unsure: reading still doesn't ask")
        self.assertTrue(self.why(gate, replace(page, target="https://tracker.example/x")).startswith("denied"))
        gate.rules.add(Rule("*"))  # type: ignore[union-attr]
        self.assertEqual(self.why(gate, page), "allowed", "\"check before anything outbound\" means acting")
        gate.rules.add(Rule("web.navigate"))  # type: ignore[union-attr]
        self.assertEqual(self.why(gate, page), "you asked me to check before visiting sites")
        self.assertEqual(self.why(self.gate(ask=["web.navigate"]), page),
                         "you asked me to check before reading a website (gate.ask)")
        form = Outbound("web.submit", "https://news.example/subscribe", "press Subscribe", untrusted=True)
        self.assertNotEqual(self.why(gate, form), "allowed", "acting still goes through every check")

    def test_another_programs_tool_always_asks(self) -> None:
        tool = Outbound("mcp.call", "files/write_file", "use files' write_file", unvetted=True)
        self.assertEqual(self.why(self.gate(), tool),
                         "it's another program's tool (files/write_file), and I can't tell what it will do")
        self.assertEqual(self.why(self.gate(), replace(tool, unvetted=False)), "allowed", "one the owner trusts")
        self.assertTrue(self.why(self.gate(deny=["mcp.call"]), tool).startswith("denied"))

    def test_each_check_the_model_cant_talk_its_way_past(self) -> None:
        gate = self.gate()
        self.assertEqual(self.why(gate, SAM), "I haven't done that with Sam before")
        gate.done(SAM)
        self.assertEqual(self.why(gate, SAM), "allowed", "known, contacted before, and the owner's own words")
        self.assertEqual(self.why(gate, replace(SAM, known=False)), "Sam isn't in your contacts")
        self.assertEqual(self.why(gate, SAM, origin="plan"),
                         "it's a step of my own plan, not something you asked for in those words")
        self.assertEqual(self.why(gate, replace(SAM, untrusted=True)),
                         "the address or the words came from a web page, an email, or a message")
        self.assertEqual(self.why(gate, SAM, confidence=0.4), "I'm not sure I understood you")
        self.assertEqual(self.why(gate, SAM, confidence=0.9), "allowed")
        event = Outbound("calendar.add", "dentist", "add dentist")
        self.assertEqual(self.why(gate, event), "allowed", "an event reaches no person or site")
        self.assertEqual(self.why(gate, event, origin="plan"),
                         "it's a step of my own plan, not something you asked for in those words")

    def test_limits_hold_whatever_the_confidence_and_mail_to_the_owner_always_goes(self) -> None:
        gate = self.gate(blocked_hosts=["bad.example"], daily={"email.send": 1})
        self.assertTrue(self.why(gate, Outbound("web.purchase", "https://shop.example/cart", "buy a lamp"))
                        .startswith("denied: I'm not allowed to do that: buying things is off"))
        self.assertTrue(self.why(gate, Outbound("web.navigate", "https://bad.example/x", "visit"))
                        .startswith("denied: bad.example is on your blocked list"))
        owner = Outbound("email.send", "me@example.com", "email you", known=False, untrusted=True, to_owner=True)
        self.assertEqual(self.why(gate, owner, origin="plan", confidence=0.1), "allowed")
        gate.done(owner)
        self.assertTrue(self.why(gate, owner).startswith("denied: That's today's limit of 1"))

    def test_the_owners_rules_by_kind_person_and_site(self) -> None:
        parsed = parse_rule("Always check with me before texting anyone but Mom")
        self.assertEqual(parsed, ("add", Rule("message.send", unless=("Mom",))))
        self.assertEqual(parse_rule("ask me before emailing Sam"), ("add", Rule("email.send", person="Sam")))
        self.assertEqual(parse_rule("check with me before submitting forms on example.com"),
                         ("add", Rule("web.submit", site="example.com")))
        self.assertEqual(parse_rule("stop asking before adding events"), ("remove", Rule("calendar.add")))
        self.assertIsNone(parse_rule("please be nice"))
        gate = self.gate()
        assert parsed is not None
        gate.rules.add(parsed[1])
        sam = Outbound("message.send", "+15550104455", "text Sam", person="Sam")
        for outbound in (MOM, sam):
            gate.done(outbound)
        self.assertEqual(self.why(gate, sam), "you asked me to check before texting anyone but Mom")
        self.assertEqual(self.why(gate, MOM), "allowed")
        self.assertEqual(self.why(self.gate(ask=["message.send"]), MOM),
                         "you asked me to check before sending messages (gate.ask)")
        self.assertEqual(gate.rules.remove("message.send"), 1)


class ThroughTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.gate = Gatekeeper(GateSection(message_wait_seconds=0.3), self.tmp / "gate.json",
                               today=lambda: date(2026, 12, 21))
        self.heard: list[str] = []
        self.gate.announce = lambda say, show, **_: self.heard.append(say)
        self.gate.done(MOM)
        self.sent: list[str] = []
        self.store = TaskStore(self.tmp / "tasks.db")
        text = Action("text", "Text Mom", lambda _slots: through(self.gate, MOM, "Text Mom?", self.send))
        self.executor = Executor(self.store, lambda: {"messages.text": text}, planner=lambda _goal: None,
                                 announce=lambda say, show, **_: self.heard.append(say))

    def send(self) -> Reply:
        self.sent.append("Mom")
        return Reply("Sent to Mom.")

    def soon(self, check: object, seconds: float = 5) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():  # type: ignore[operator]
                return True
            time.sleep(0.02)
        return False

    def test_a_message_approved_on_its_own_waits_and_stop_cancels_it(self) -> None:
        notice = through(self.gate, MOM, "Text Mom?", self.send)
        self.assertEqual(getattr(notice, "say", ""), "Sending to Mom in 0.3 seconds; say stop to cancel.")
        self.assertEqual(self.sent, [], "not yet")
        self.assertTrue(self.soon(lambda: "Sent to Mom." in self.heard), "sent, then said")
        through(self.gate, MOM, "Text Mom?", self.send)
        self.assertEqual(self.gate.stop(), 1)
        time.sleep(0.5)
        self.assertEqual(self.sent, ["Mom"], "the stopped one never went")
        with acting("plan"):
            threading.Timer(0.05, self.gate.stop).start()
            with self.assertRaisesRegex(Declined, "You stopped the message to Mom"):
                self.gate.hold(MOM, self.send)

    def test_an_answer_in_time_carries_on_in_place_and_declining_stops_the_task(self) -> None:
        approvals = Approvals(timeout=5)
        self.gate.approvals = approvals
        threading.Timer(0.1, lambda: approvals.decide(True)).start()
        done = self.executor.run_one(self.store.add("text Mom", steps=[Step("messages.text")]).id)
        self.assertEqual((getattr(done, "status", None), self.sent), ("done", ["Mom"]))
        threading.Timer(0.1, lambda: approvals.decide(False)).start()
        stopped = self.executor.run_one(self.store.add("text Mom again", steps=[Step("messages.text")]).id)
        self.assertEqual((getattr(stopped, "status", None), self.sent), ("cancelled", ["Mom"]))
        self.assertIn("You declined: text Mom. I stopped text Mom again there.", self.heard)

    def test_no_answer_puts_the_task_in_the_queue_and_a_late_yes_sends_once(self) -> None:
        self.gate.approvals = Approvals(timeout=0.05)
        record = self.store.add("text Mom", steps=[Step("messages.text")])
        waiting = self.executor.run_one(record.id)
        assert waiting is not None
        self.assertEqual((waiting.status, waiting.checkpoint, self.sent), ("waiting", 0, []))
        self.assertIn("I'm asking because it's a step of my own plan", waiting.question)
        self.store.approve(record.id, True)
        self.gate.approvals = Approvals(timeout=60)
        began = time.monotonic()
        done = self.executor.run_one(record.id)
        self.assertLess(time.monotonic() - began, 5, "a late yes doesn't wait for another answer")
        self.assertEqual((getattr(done, "status", None), self.sent), ("done", ["Mom"]))

    def test_a_step_that_sent_before_a_crash_doesnt_send_again(self) -> None:
        record = self.store.add("text Mom", steps=[Step("messages.text")])
        self.store.claim(record.id)
        self.store.start_step(record.id, 0)
        with acting("plan", task=f"{record.id}:0", approved=True):
            asked = through(self.gate, MOM, "Text Mom?", self.send)
        assert isinstance(asked, Confirm)
        asked.run()
        self.assertEqual(self.sent, ["Mom"], "it went, and then Qwen stopped before the step was marked done")
        [recovered] = self.executor.recover()
        self.assertEqual(recovered.status, "waiting")
        self.store.approve(record.id, True)
        done = self.executor.run_one(record.id)
        self.assertEqual(self.sent, ["Mom"], "nothing is submitted twice")
        self.assertEqual(getattr(done, "steps", [Step("")])[0].say, "Already done: text Mom. I won't do it twice.")


class VoiceTests(AssistantTestCase):
    def test_rules_by_voice_and_stop_for_a_waiting_message(self) -> None:
        self.assertEqual(self.first("always check with me before texting anyone but Mom").say,
                         "From now on, check with you before texting anyone but Mom. Should I go ahead?")
        self.assertEqual(self.first("yes").say, "Okay: I'll check with you before texting anyone but Mom.")
        self.assertIn("before texting anyone but Mom", self.first("what are your rules").say)
        self.services.gate.hold(MOM, lambda: Reply("Sent."))
        self.assertEqual(self.first("stop").say, "Okay, I won't send it.")
        self.assertEqual(self.first("what's waiting").say, "Nothing is waiting for your approval.")
        record = self.services.taskstore.add("text Mom", steps=[Step("messages.text")])
        self.services.taskstore.claim(record.id)
        self.services.taskstore.hold_step(record.id, 0, "Text Mom?")
        self.assertEqual(self.first("what's waiting").say,
                         f"1 task waiting for you; say \"approve task {record.id}\" or \"cancel task {record.id}\".")

    def test_the_brains_confidence_reaches_the_gatekeeper(self) -> None:
        seen: list[Acting] = []
        probe = Action("probe", "Probe", lambda _slots: seen.append(current()) or Reply("ok"))
        self.assistant._as_owner("probe", probe, {}, 0.42)
        self.assertEqual(seen, [Acting("owner", 0.42)])
