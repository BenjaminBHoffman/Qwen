"""Announcements (Q-NOTE1 to Q-NOTE4): phase Q5. Said first, then a notification when nobody answers; quiet hours
and the Mac's Focus skip the speaking; mid-conversation, a pause and a brief mention."""

from __future__ import annotations

import base64
import json
import threading
import time
import types
import unittest
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from assistant.core import net
from assistant.core.announce import Announcement, Announcer, QuietHours, _Item, notification, window_link
from assistant.core.doctor import _announcements
from assistant.core.executor import Executor
from assistant.core.focus import NO_ACCESS, FocusState, FocusWatch, focus_state
from assistant.core.gate import Approvals, Gatekeeper, Outbound, acting
from assistant.core.lifecycle import Lifecycle
from assistant.core.notify import Notifier
from assistant.core.plugin import Action, Confirm, Reply
from assistant.core.services import start
from assistant.core.settings import ConfigError, GateSection, load_settings
from assistant.core.taskstore import Step, TaskRecord, TaskStore
from assistant.voice import app
from assistant.voice.assistant import REMIND
from tests.helpers import TempDirTestCase, make_home
from tests.test_lifecycle import Clock

HOST = "mac.tail1234.ts.net"
MORNING = datetime(2026, 12, 22, 10, 0).astimezone()
LATE = datetime(2026, 12, 22, 23, 0).astimezone()
WORK = {"com.apple.focus.work": {"mode": {"name": "Work", "modeIdentifier": "com.apple.focus.work"},
                                 "triggers": {"triggers": []}}}


class Pushed:
    """The open windows, as the announcer sees them."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, say: str, show: str, *, kind: str, speak: bool, target: str, listen: float) -> int:
        self.events.append({"say": say, "show": show, "kind": kind, "speak": speak, "target": target,
                            "listen": listen})
        return len(self.events)


class Sent(Notifier):
    """The notifier, as the announcer and the services see it."""

    def __init__(self) -> None:
        super().__init__(desktop=False)
        self.notices: list[dict[str, Any]] = []

    def send(self, title: str, message: str, *, link: str = "", urgent: bool = False,
             actions: Sequence[tuple[str, str]] = (), kind: str = "", target: str = "") -> list[str]:
        self.notices.append({"title": title, "message": message, "link": link, "urgent": urgent,
                             "actions": tuple(actions), "kind": kind, "target": target})
        return []

    __call__ = send

    @property
    def said(self) -> list[tuple[str, str]]:
        return [(notice["title"], notice["message"]) for notice in self.notices]


class QuietHoursTests(TempDirTestCase):
    def test_quiet_hours_across_midnight_and_within_a_day(self) -> None:
        night = QuietHours.parse("22:00-07:00")
        for hour, minute, quiet in ((21, 59, False), (22, 0, True), (3, 0, True), (6, 59, True), (7, 0, False),
                                    (12, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02d}"):
                self.assertEqual(night.covers(datetime(2026, 12, 22, hour, minute).astimezone()), quiet)
        lunch = QuietHours.parse(" 12:30 - 13:15 ")
        self.assertEqual([lunch.covers(datetime(2026, 12, 22, h, m)) for h, m in ((12, 29), (12, 30), (13, 15))],
                         [False, True, False])
        self.assertEqual((night.describe(), lunch.describe()), ("10 PM to 7 AM", "12:30 PM to 1:15 PM"))
        for none in ("", "off", "  "):
            self.assertFalse(QuietHours.parse(none).covers(LATE))
            self.assertEqual(QuietHours.parse(none).describe(), "none")

    def test_anything_else_is_refused_plainly(self) -> None:
        for bad in ("10pm-7am", "22:00", "25:00-07:00", "22:00-22:00", "22:00\u201307:00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                QuietHours.parse(bad)

    def test_a_bad_setting_names_the_file_and_the_fix(self) -> None:
        with self.assertRaises(ConfigError) as caught:
            load_settings(make_home(self.tmp, "announce:\n  quiet_hours: 10pm-7am\n"))
        message = str(caught.exception)
        self.assertIn("assistant.yaml", message)
        self.assertIn('announce.quiet_hours must be two 24-hour times such as "22:00-07:00"', message)


class NotificationTests(unittest.TestCase):
    def test_a_mention_is_the_brief_or_the_first_sentence(self) -> None:
        self.assertEqual(Announcement("Rain at 4. Bring a coat.").mention(), "Rain at 4.")
        self.assertEqual(Announcement("Done.", brief=" I finished it. ").mention(), "I finished it.")
        self.assertEqual(Announcement("No full stop").mention(), "No full stop")

    def test_an_approval_opens_the_window_on_it_with_approve_and_decline(self) -> None:
        notice = notification([Announcement("I need your approval: text Sam.", kind="approval", target="3")],
                              name="Qwen", host=HOST)
        self.assertEqual((notice.title, notice.link, notice.urgent),
                         ("Qwen: needs your approval", f"https://{HOST}/?approval=3", True))
        self.assertEqual(notice.actions, (("Open", f"https://{HOST}/?approval=3"),
                                          ("Approve", f"https://{HOST}/?approval=3&answer=approve"),
                                          ("Decline", f"https://{HOST}/?approval=3&answer=decline")))
        self.assertEqual(window_link(HOST, "task 5"), f"https://{HOST}/?approval=task+5")

    def test_other_kinds_open_the_window_and_without_remote_access_nothing_is_linked(self) -> None:
        done = notification([Announcement("Rain at 4.", kind="done")], name="Qwen", host=HOST)
        self.assertEqual((done.title, done.link, done.urgent, done.actions),
                         ("Qwen: finished", f"https://{HOST}/", False, (("Open", f"https://{HOST}/"),)))
        for kind, title in (("failed", "Qwen: something went wrong"), ("reminder", "Qwen: reminder"),
                            ("info", "Qwen")):
            self.assertEqual(notification([Announcement("x", kind=kind)], name="Qwen").title, title)
        local = notification([Announcement("x", kind="approval", target="3")], name="Qwen")
        self.assertEqual((local.link, local.actions), ("", ()), "a link to 127.0.0.1 means nothing on the phone")

    def test_several_at_once_are_one_list(self) -> None:
        notice = notification([Announcement("A. More.", kind="done"), Announcement("B.", kind="reminder",
                                                                                   urgent=True)],
                              name="Qwen", host=HOST)
        self.assertEqual((notice.title, notice.message, notice.urgent, notice.actions),
                         ("Qwen: 2 updates", "- A.\n- B.", True, (("Open", f"https://{HOST}/"),)))


class AnnouncerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.wall = MORNING
        self.pushed, self.sent = Pushed(), Sent()
        self.talking = self.conversing = False
        self.focus: bool | None = False
        self.announcer = Announcer(push=self.pushed, notify=self.sent, name="Qwen", listen_seconds=20,
                                   quiet=QuietHours.parse("22:00-07:00"), focus=lambda: self.focus,
                                   talking=lambda: self.talking, conversing=lambda: self.conversing,
                                   clock=self.clock, wall=lambda: self.wall)

    def later(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.announcer.tick()


class SpeakThenNotifyTests(AnnouncerTestCase):
    def test_said_and_answered_means_no_notification(self) -> None:
        self.announcer.announce(Announcement("I finished the research.", kind="done"))
        [event] = self.pushed.events
        self.assertEqual((event["speak"], event["listen"], event["kind"]), (True, 20, "done"))
        self.later(2)
        self.assertTrue(self.announcer.heard(1, "spoken", 2.0))
        self.later(5)
        self.announcer.owner_active()
        self.later(60)
        self.assertEqual((self.sent.notices, self.announcer.waiting()), ([], 0))

    def test_said_without_an_answer_becomes_a_notification_after_twenty_seconds(self) -> None:
        self.announcer.announce(Announcement("I finished the research.", kind="done"))
        self.later(2)
        self.announcer.heard(1, "spoken", 2.0)
        self.later(19.9)
        self.assertEqual(self.sent.notices, [])
        self.later(0.2)
        self.assertEqual(self.sent.said, [("Qwen: finished", "I finished the research.")])
        self.later(120)
        self.assertEqual(len(self.sent.notices), 1, "once")

    def test_when_no_window_says_it_the_notification_goes_out_after_ten_seconds(self) -> None:
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.later(9.9)
        self.assertEqual(self.sent.notices, [])
        self.later(0.2)
        self.assertEqual(self.sent.said, [("Qwen: finished", "Rain at 4.")])

    def test_a_busy_window_gets_a_minute_and_then_the_usual_wait(self) -> None:
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.announcer.heard(1, "pending")
        self.later(30)
        self.assertEqual(self.sent.notices, [])
        self.announcer.heard(1, "spoken", 3.0)
        self.later(19)
        self.assertEqual(self.sent.notices, [])
        self.later(2)
        self.assertEqual(len(self.sent.notices), 1)
        self.announcer.announce(Announcement("Snow at 6.", kind="done"))
        self.announcer.heard(2, "pending")
        self.later(59)
        self.assertEqual(len(self.sent.notices), 1)
        self.later(2)
        self.assertEqual(self.sent.said[-1], ("Qwen: finished", "Snow at 6."), "promised, never said: a notification")

    def test_only_an_answer_after_it_began_counts(self) -> None:
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.later(0.5)
        self.announcer.owner_active()
        self.later(2.5)
        self.announcer.heard(1, "spoken", 2.0)
        self.later(21)
        self.assertEqual(len(self.sent.notices), 1, "the request came before Qwen started saying it")

    def test_got_it_answers_it_even_before_the_report(self) -> None:
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.assertTrue(self.announcer.heard(1, "ack"))
        self.later(120)
        self.assertEqual((self.sent.notices, self.announcer.waiting()), ([], 0))

    def test_notifications_due_together_go_out_as_one(self) -> None:
        for say in ("A.", "B.", "C."):
            self.announcer.announce(Announcement(say, kind="done"))
        self.later(11)
        self.assertEqual(self.sent.said, [("Qwen: 3 updates", "- A.\n- B.\n- C.")])

    def test_unknown_reports_are_refused_and_failures_never_reach_the_caller(self) -> None:
        self.assertFalse(self.announcer.heard(99, "spoken", 1.0))
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.assertFalse(self.announcer.heard(1, "sung"))

        def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the window is gone")

        failing = Announcer(push=broken, notify=broken, clock=self.clock, wall=lambda: self.wall)
        with self.assertLogs("assistant.core.announce", level="ERROR"):
            failing.announce(Announcement("Rain at 4.", kind="done"))
            self.clock.advance(11)
            failing.tick()


class QuietTests(AnnouncerTestCase):
    def test_quiet_hours_show_it_silently_and_notify_at_once(self) -> None:
        self.wall = LATE
        self.announcer.announce(Announcement("Reminder: call Mom.", kind="reminder"))
        self.assertEqual([(event["speak"], event["listen"]) for event in self.pushed.events], [(False, 0.0)])
        self.assertEqual(self.sent.said, [("Qwen: reminder", "Reminder: call Mom.")])

    def test_the_macs_focus_does_the_same_and_an_unknown_focus_doesnt(self) -> None:
        self.focus = True
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.assertEqual((self.pushed.events[-1]["speak"], len(self.sent.notices)), (False, 1))
        self.focus = None
        self.announcer.announce(Announcement("Snow at 6.", kind="done"))
        self.assertEqual((self.pushed.events[-1]["speak"], len(self.sent.notices)), (True, 1))

    def test_quiet_hours_that_begin_while_one_waits_for_a_pause_turn_it_into_a_notification(self) -> None:
        self.talking = True
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.wall = LATE
        self.talking = False
        self.later(1)
        self.assertEqual(([event["speak"] for event in self.pushed.events], len(self.sent.notices)), ([False], 1))


class ConversationTests(AnnouncerTestCase):
    def test_mid_turn_it_waits_for_the_pause_then_says_it_briefly_with_the_detail_on_screen(self) -> None:
        self.talking = self.conversing = True
        self.announcer.announce(Announcement("Good morning. Three new matches. Rain later.", "## Jobs", kind="done",
                                             brief="I finished the morning brief; it's on screen."))
        self.later(30)
        self.assertEqual(self.pushed.events, [], "not while the owner is talking")
        self.talking = False
        self.later(1)
        [event] = self.pushed.events
        self.assertEqual(event["say"], "I finished the morning brief; it's on screen.")
        self.assertEqual(event["show"], "Good morning. Three new matches. Rain later.\n\n## Jobs")

    def test_out_of_a_conversation_it_says_it_all(self) -> None:
        self.announcer.announce(Announcement("Good morning. Three new matches.", kind="done", brief="Short."))
        self.assertEqual(self.pushed.events[0]["say"], "Good morning. Three new matches.")

    def test_a_long_conversation_holds_it_two_minutes_at_most(self) -> None:
        self.talking = True
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.later(119)
        self.assertEqual(self.pushed.events, [])
        self.later(2)
        self.assertEqual(len(self.pushed.events), 1)

    def test_a_check_from_another_thread_still_sees_the_owner_talking(self) -> None:
        """Found reviewing Q5: a check that found nothing held didn't ask whether the owner was talking, so an
        announcement that arrived between its first look and its second was released mid-turn. The lock below lets
        another thread's announcement in just before the second look, as the scheduler can."""
        self.talking = True
        announcer, real, taken = self.announcer, self.announcer._lock, [0]

        class Interleaving:
            def __enter__(self) -> None:
                real.acquire()
                taken[0] += 1
                if taken[0] == 2:
                    announcer._items[99] = _Item(99, Announcement("Rain at 4.", kind="done"), announcer._clock())

            def __exit__(self, *_exc: object) -> None:
                real.release()

        announcer._lock = Interleaving()  # type: ignore[assignment]
        announcer.tick()
        announcer._lock = real
        announcer._items[99] = announcer._items.get(99) or _Item(99, Announcement("x"), self.clock())
        announcer.tick()
        self.assertEqual(self.pushed.events, [], "held: the owner is talking")

    def test_a_notice_is_said_at_once_even_mid_turn_and_never_notified(self) -> None:
        self.talking = True
        self.announcer.announce(Announcement("Sending to Sam in ten seconds; say stop to cancel.", kind="notice"))
        self.assertEqual([(event["speak"], event["listen"]) for event in self.pushed.events], [(True, 0.0)])
        self.later(300)
        self.wall = LATE
        self.announcer.announce(Announcement("Sending to Mom in ten seconds; say stop to cancel.", kind="notice"))
        self.later(300)
        self.assertEqual((self.pushed.events[-1]["speak"], self.sent.notices), (False, []))


class ApprovalTests(AnnouncerTestCase):
    def test_an_approval_waits_for_a_decision_not_just_any_answer(self) -> None:
        self.announcer.announce(Announcement("I need your approval: text Sam.", kind="approval", target="3",
                                             settled=lambda: False))
        self.assertEqual(self.pushed.events[0]["target"], "3")
        self.announcer.heard(1, "spoken", 2.0)
        self.announcer.owner_active()
        self.later(21)
        self.assertEqual(self.sent.said, [("Qwen: needs your approval", "I need your approval: text Sam.")])

    def test_deciding_settles_it_before_the_notification_and_before_its_said(self) -> None:
        decided = [False]
        self.announcer.announce(Announcement("I need your approval: text Sam.", kind="approval", target="3",
                                             settled=lambda: decided[0]))
        self.announcer.heard(1, "spoken", 2.0)
        decided[0] = True
        self.later(60)
        self.assertEqual(self.sent.notices, [])
        self.talking = True
        self.announcer.announce(Announcement("I need your approval: text Mom.", kind="approval", target="4",
                                             settled=lambda: True))
        self.talking = False
        self.later(60)
        self.assertEqual((len(self.pushed.events), self.sent.notices), (1, []), "decided elsewhere: never said")


class ApprovalSourceTests(TempDirTestCase):
    def test_a_background_approval_announces_itself_and_settles_when_answered(self) -> None:
        told: list[tuple[str, dict[str, Any]]] = []
        approvals = Approvals(lambda say, show, **more: told.append((say, more)), timeout=5)
        answers: list[bool | None] = []
        asking = threading.Thread(target=lambda: answers.append(approvals.ask(
            Outbound("message.send", "+15550104455", "text Sam", person="Sam"), why="Sam isn't in your contacts")))
        asking.start()
        deadline = time.monotonic() + 5
        while not told and time.monotonic() < deadline:
            time.sleep(0.01)
        say, more = told[0]
        self.assertEqual((more["kind"], more["target"]), ("approval", "1"))
        self.assertEqual(more["brief"], "I need your approval: text Sam. Say approve or decline.")
        self.assertFalse(more["settled"]())
        self.assertEqual(approvals.waiting()[0].why, "Sam isn't in your contacts")
        approvals.decide(True, 1)
        asking.join(5)
        self.assertEqual((more["settled"](), answers, approvals.is_waiting(1)), (True, [True], False))

    def test_the_message_wait_is_a_notice(self) -> None:
        gate = Gatekeeper(GateSection(message_wait_seconds=0.05), self.tmp / "gate.json")
        told: list[dict[str, Any]] = []
        gate.announce = lambda say, show, **more: told.append({"say": say, **more})
        with acting("plan"):
            gate.hold(Outbound("message.send", "+15550104455", "text Sam", person="Sam"), lambda: Reply("Sent."))
        self.assertEqual(told, [{"say": "Sending to Sam in 0.05 seconds; say stop to cancel.", "kind": "notice"}])


class FocusTests(TempDirTestCase):

    def write(self, assertions: dict[str, Any], configurations: Any) -> Path:
        folder = self.tmp / "DB"
        folder.mkdir(exist_ok=True)
        (folder / "Assertions.json").write_text(json.dumps({"data": [assertions]}), encoding="utf-8")
        (folder / "ModeConfigurations.json").write_text(json.dumps({"data": [{"modeConfigurations":
                                                                              configurations}]}), encoding="utf-8")
        return folder

    def test_a_focus_turned_on_by_hand_with_its_name(self) -> None:
        record = {"assertionDetails": {"assertionDetailsModeIdentifier": "com.apple.focus.work"},
                  "assertionStartDateTimestamp": 20.0}
        older = {"assertionDetails": {"assertionDetailsModeIdentifier": "com.apple.focus.sleep"},
                 "assertionStartDateTimestamp": 10.0}
        folder = self.write({"storeAssertionRecords": [older, record]}, WORK)
        self.assertEqual(focus_state(MORNING, folder), FocusState(True, "Work"))
        listed = self.write({"storeAssertionRecords": [record]}, list(WORK.values()))
        self.assertEqual(focus_state(MORNING, listed), FocusState(True, "Work"), "a list of modes reads the same")

    def test_a_scheduled_focus_by_its_times_across_midnight(self) -> None:
        trigger = {"enabledSetting": 2, "timePeriodStartTimeHour": 22, "timePeriodStartTimeMinute": 30,
                   "timePeriodEndTimeHour": 6, "timePeriodEndTimeMinute": 0}
        sleep = {"com.apple.sleep.sleep-mode": {"mode": {"name": "Sleep"}, "triggers": {"triggers": [trigger]}}}
        folder = self.write({}, sleep)
        for hour, minute, on in ((22, 29, False), (22, 30, True), (5, 59, True), (6, 0, False), (12, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02d}"):
                state = focus_state(datetime(2026, 12, 22, hour, minute).astimezone(), folder)
                self.assertEqual((state.on, state.name if on else ""), (on, "Sleep" if on else ""))
        off = self.write({}, {"x": {"mode": {"name": "Sleep"}, "triggers": {"triggers": [{**trigger,
                                                                                          "enabledSetting": 1}]}}})
        self.assertFalse(focus_state(LATE, off).on, "a schedule that's switched off")

    def test_missing_keys_count_as_nothing_set(self) -> None:
        self.assertEqual(focus_state(LATE, self.write({}, {})), FocusState(False))
        folder = self.write({"storeAssertionRecords": None}, {"x": {"triggers": {"triggers": [{"enabledSetting": 2}]}}})
        self.assertEqual(focus_state(LATE, folder), FocusState(False))

    def test_what_cant_be_read_is_unknown_with_the_reason(self) -> None:
        self.assertIsNone(focus_state(LATE, self.tmp / "nowhere").on)
        folder = self.write({}, {})

        def refused(path: Path) -> str:
            raise PermissionError(f"Operation not permitted: {path}")

        self.assertEqual(focus_state(LATE, folder, read=refused), FocusState(None, why=NO_ACCESS))
        (folder / "Assertions.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(focus_state(LATE, folder).on)

    def test_the_watch_reads_at_most_every_fifteen_seconds_and_says_why_once(self) -> None:
        clock, reads = Clock(), []

        def read() -> FocusState:
            reads.append(clock.now)
            return FocusState(None, why=NO_ACCESS)

        watch = FocusWatch(read, clock=clock)
        with self.assertLogs("assistant.core.focus", level="INFO") as logged:
            self.assertIsNone(watch())
            self.assertIsNone(watch())
            clock.advance(15)
            watch()
        self.assertEqual((len(reads), len(logged.records)), (2, 1))


class NotifierTests(unittest.TestCase):
    def test_a_push_carries_its_link_view_buttons_and_a_safe_title(self) -> None:
        calls: list[dict[str, Any]] = []

        def request(method: str, url: str, **options: Any) -> net.HttpResponse:
            calls.append({"method": method, "url": url, **options})
            return net.HttpResponse(200, {}, b"")

        notifier = Notifier(desktop=False, ntfy_topic="qwen-a1b2c3", request=request)
        link = f"https://{HOST}/?approval=3"
        heading = "Qwén: needs your approval"
        problems = notifier.send(heading, "I need your approval: text Sam.", link=link,
                                 urgent=True, actions=[("Open", link), ("Approve, now", f"{link}&answer=approve"),
                                                       ("Insecure", "http://example.com/"), ("Fourth", link)])
        self.assertEqual(problems, [])
        headers = calls[0]["headers"]
        title = base64.b64encode(heading.encode()).decode()
        self.assertEqual((calls[0]["url"], headers["Title"], headers["Priority"], headers["Click"]),
                         ("https://ntfy.sh/qwen-a1b2c3", f"=?UTF-8?B?{title}?=", "high", link))
        self.assertEqual(headers["Actions"], f"view, Open, {link}, clear=true; "
                                             f"view, Approve now, {link}&answer=approve, clear=true")
        notifier.send("Qwen", "Rain at 4.")
        self.assertEqual(set(calls[1]["headers"]), {"Title", "Priority"}, "no link, no buttons")

    def test_the_banner_passes_its_text_as_arguments(self) -> None:
        runs: list[list[str]] = []

        def run(argv: list[str], **_options: Any) -> Any:
            runs.append(argv)
            return types.SimpleNamespace(returncode=0)

        Notifier(desktop=True, run=run).send("Qwen: finished", 'He said "hi" & left')
        self.assertEqual(runs[0][0], "osascript")
        self.assertEqual(runs[0][-2:], ['He said "hi" & left', "Qwen: finished"])


class ServicesAnnounceTests(TempDirTestCase):
    SETTINGS = ("plugins: []\nnotify:\n  desktop: false\nremote:\n  enabled: true\n  hostname: mac.tail1234.ts.net\n"
                "brain:\n  model: local/qwen4\n")

    def test_without_a_voice_server_it_notifies_at_once_with_its_heading_and_buttons(self) -> None:
        sent = Sent()
        services = start(make_home(self.tmp, self.SETTINGS), backends={}, builtin={}, notifier=sent)
        services.announce("I need your approval: text Sam.", kind="approval", target="3", urgent=True)
        self.assertEqual(sent.notices, [{"title": "Qwen: needs your approval",
                                         "message": "I need your approval: text Sam.",
                                         "link": f"https://{HOST}/?approval=3", "urgent": True,
                                         "actions": notification([Announcement("x", kind="approval", target="3")],
                                                                 name="Qwen", host=HOST).actions,
                                         "kind": "approval", "target": "3"}])
        services.announce("Sending to Sam in ten seconds; say stop to cancel.", kind="notice")
        self.assertEqual(len(sent.notices), 1, "a notice is moot once a notification could arrive")

    def test_with_an_announcer_everything_goes_through_it(self) -> None:
        sent = Sent()
        services = start(make_home(self.tmp, self.SETTINGS), backends={}, builtin={}, notifier=sent)
        heard: list[Announcement] = []
        services.announcer = types.SimpleNamespace(announce=heard.append)
        services.announce("Rain at 4.", "Rain.", kind="done", brief="Rain later.")
        self.assertEqual((heard, sent.notices), ([Announcement("Rain at 4.", "Rain.", kind="done",
                                                               brief="Rain later.")], []))

    def test_the_doctor_says_how_announcements_reach_the_owner(self) -> None:
        services = start(make_home(self.tmp, "plugins: []\nnotify:\n  desktop: false\n"), backends={}, builtin={},
                         notifier=Sent())
        checks = {check.name: check for check in _announcements(services, lambda: FocusState(True, "Work"))}
        self.assertIn("quiet hours: 10 PM to 7 AM", checks["announcements"].detail)
        self.assertFalse(checks["notifications"].ok, "nothing would reach the owner")
        self.assertEqual(checks["focus"].detail, "on (Work), so Qwen keeps quiet")
        unknown = _announcements(services, lambda: FocusState(None, why=NO_ACCESS))[-1]
        self.assertTrue(unknown.ok, "quiet hours still work")
        self.assertIn("Full Disk Access", unknown.detail)


class ExecutorAnnouncementTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = TaskStore(self.tmp / "tasks.db")
        self.told: list[dict[str, Any]] = []

        def broken(_slots: Any) -> Reply:
            raise RuntimeError("the site is down")

        actions = {
            "weather.today": Action("today", "Say today's weather", lambda _slots: Reply("Rain at 4.")),
            "news.read": Action("read", "Read the news", lambda _slots: Reply("Markets rose. Rain later.")),
            REMIND: Action("remind", "Say a reminder", app.say_reminder, slots=("text",)),
            "mail.send": Action("send", "Send an email",
                                lambda _slots: Confirm("Send it to Sam?", lambda: Reply("Sent."))),
            "site.fail": Action("fail", "Fail", broken),
        }
        self.executor = Executor(self.store, lambda: actions, planner=lambda _goal: None,
                                 announce=lambda say, show, **more: self.told.append({"say": say, **more}),
                                 kinds={REMIND: "reminder"})

    def run_task(self, title: str, *steps: Step) -> TaskRecord | None:
        return self.executor.run_one(self.store.add(title, title=title, steps=list(steps)).id)

    def test_each_ending_is_announced_as_its_kind(self) -> None:
        self.run_task("checking the weather", Step("weather.today"))
        self.run_task("reading the news", Step("news.read"))
        self.run_task("the reminder", Step(REMIND, {"text": "call the bank."}))
        with self.assertLogs("assistant.core.executor", level="ERROR"):
            self.run_task("checking the site", Step("site.fail"))
        self.assertEqual([(item["kind"], item["say"], item["brief"]) for item in self.told], [
            ("done", "Rain at 4.", ""),
            ("done", "Markets rose. Rain later.", "I finished reading the news; it's on screen."),
            ("reminder", "Reminder: call the bank.", ""),
            ("failed", "I stopped checking the site at step 1: fail didn't work.", ""),
        ])

    def test_a_task_waiting_for_the_owner_is_an_approval_of_that_task(self) -> None:
        record = self.run_task("telling Sam", Step("mail.send"))
        assert record is not None
        [told] = self.told
        self.assertEqual((told["kind"], told["target"], told["say"]),
                         ("approval", f"task {record.id}", "Telling Sam needs you: Send it to Sam?"))
        self.assertEqual(told["brief"], f"Telling Sam needs your approval; say approve task {record.id}, or cancel.")
        self.assertFalse(told["settled"]())
        self.store.approve(record.id, False)
        self.assertTrue(told["settled"](), "declined, so there's nothing left to ask")

    def test_a_failing_announcement_is_logged_and_the_task_keeps_its_ending(self) -> None:
        def failing(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("no window")

        executor = Executor(self.store, lambda: {"weather.today": Action("today", "Weather",
                                                                         lambda _slots: Reply("Rain."))},
                            planner=lambda _goal: None, announce=failing)
        with self.assertLogs("assistant.core.executor", level="ERROR") as logged:
            done = executor.run_one(self.store.add("w", steps=[Step("weather.today")]).id)
        self.assertEqual(getattr(done, "status", None), "done")
        self.assertFalse(any("can't be failed" in line for line in logged.output), "it never tried to fail it")


class WiringTests(TempDirTestCase):
    SETTINGS = ("plugins: []\nnotify:\n  desktop: false\nannounce:\n  listen_seconds: 15\n  quiet_hours: \"\"\n"
                "  focus: false\nremote:\n  enabled: true\n  hostname: mac.tail1234.ts.net\n")

    def test_the_voice_servers_announcer_follows_the_settings_and_the_owners_turns(self) -> None:
        services = start(make_home(self.tmp, self.SETTINGS), backends={}, builtin={}, notifier=Sent())
        pushed: list[tuple[str, dict[str, Any]]] = []

        def push(say: str, show: str, **more: Any) -> Any:
            pushed.append((say, more))
            return types.SimpleNamespace(id=len(pushed))

        clock = Clock()
        life = Lifecycle(clock=clock)
        announcer = app.make_announcer(services, types.SimpleNamespace(push=push), life)
        self.assertEqual((announcer.listen_seconds, announcer.host, announcer.quiet.describe()),
                         (15, HOST, "none"))
        life.interaction("the Mac")
        announcer.announce(Announcement("Good morning. Rain later.", kind="done", brief="The brief is ready."))
        self.assertEqual(pushed, [], "held while the owner is in a turn")
        clock.advance(9)
        announcer.tick()
        self.assertEqual(pushed[0][0], "The brief is ready.", "mentioned briefly: still in the conversation")
        self.assertEqual(app.say_reminder({"text": " call the bank. "}).say, "Reminder: call the bank.")
