"""Email (IMAP and SMTP stand-ins) and the Calendar app (an osascript stand-in), through the real assistant."""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from email.message import EmailMessage
from typing import Any

from assistant.core.mailbox import Mailbox
from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.core.when import parse_when
from assistant.plugins.mail.calendar import MacCalendar
from assistant.plugins.mail.plugin import MailPlugin
from assistant.voice.assistant import Assistant
from tests.helpers import TempDirTestCase, write_fake_cli


def raw(sender: str, subject: str, body: str) -> bytes:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, "me@example.com", subject
    message["Date"] = "Sat, 19 Dec 2026 08:00:00 -0500"
    message.set_content(body)
    return message.as_bytes()


class FakeIMAP:
    def __init__(self) -> None:
        self.mail = {b"1": (raw("Sam Lee <sam@example.com>", "Lunch?", "Are you free at noon?"), False),
                     b"2": (raw("Bank <alerts@bank.example>", "Statement", "Your statement is ready."), False),
                     b"3": (raw("Old <old@example.com>", "Seen already", "Old news."), True)}
        self.appended: list[tuple[str, bytes]] = []
        self.readonly: list[bool] = []

    def __call__(self, host: str, timeout: float) -> FakeIMAP:
        return self

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        assert password == "app-password"
        return "OK", [b""]

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.readonly.append(readonly)
        return "OK", [b"3"]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "SEARCH":
            criteria = [str(a) for a in args[1:]]
            wanted = criteria[criteria.index("FROM") + 1].strip('"') if "FROM" in criteria else ""
            found = [uid for uid, (message, seen) in self.mail.items()
                     if not ("UNSEEN" in criteria and seen) and wanted in message.decode()]
            return "OK", [b" ".join(found)]
        message, seen = self.mail[args[0]]
        flags = b"\\Seen" if seen else b""
        return "OK", [(b"1 (UID " + args[0] + b" FLAGS (" + flags + b") BODY[] {9}", message), b")"]

    def append(self, mailbox: str, flags: str, when: str, message: bytes) -> tuple[str, list[bytes]]:
        self.appended.append((mailbox, message))
        return "OK", [b""]

    def logout(self) -> None:
        return None


class FakeSMTP:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def __call__(self, host: str, port: int, timeout: float) -> FakeSMTP:
        return self

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        assert password == "app-password"

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


class Saturday(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Saturday:  # type: ignore[override]
        return cls(2026, 12, 19, 10, 0)


class MailTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.imap, self.smtp = FakeIMAP(), FakeSMTP()
        self.calls = self.tmp / "calendar.json"
        osascript = write_fake_cli(self.tmp, "osascript", f"""
import json, pathlib, sys
script = sys.stdin.read()
if "make new event" in script:
    pathlib.Path({str(self.calls)!r}).write_text(json.dumps(sys.argv[2:]))
    print("ok")
else:
    print("Standup\\t2026-12-19 09:30\\t2026-12-19 09:45\\tWork")
    print("Dinner with Sam\\t2026-12-19 19:00\\t2026-12-19 21:00\\tHome")
""")
        mailbox = Mailbox(user="me@example.com", password=lambda: "app-password", imap_host="imap.example",
                          smtp_host="smtp.example", imap=self.imap, smtp=self.smtp)
        calendar = MacCalendar(osascript=str(osascript))

        class Plugin(MailPlugin):
            def __init__(self, ctx: Any) -> None:
                super().__init__(ctx, mailbox=mailbox, calendar=calendar, clock=Saturday)

        self.home = Home(self.tmp / "home")
        init_home(self.home)
        self.home.assistant_yaml.write_text("plugins: [mail]\nnotify:\n  desktop: false\n"
                                            "gate:\n  daily: {email.send: 1}\n")
        self.home.contacts.write_text("contacts:\n  - name: Sam Lee\n    email: sam@example.com\n    aliases: [Sam]\n")
        self.services = start(self.home, backends={}, builtin={"mail": Plugin}, notifier=Notifier(desktop=False))
        self.assistant = Assistant(self.services)

    def say(self, text: str) -> Any:
        return self.assistant.handle(text)[0]

    def allow(self, permission: str) -> None:
        path = self.home.config / "mail.yaml"
        path.write_text(path.read_text().replace("permission: read ", f"permission: {permission} "))

    def test_reading_never_marks_anything_read(self) -> None:
        reply = self.say("check my email")
        self.assertEqual(reply.say, "You have 2 unread emails, from Bank and Sam Lee.", "newest first")
        self.assertIn("**Sam Lee**: Lunch?", reply.show)
        latest = self.say("read the latest email from Sam")
        self.assertEqual(latest.say, "From Sam Lee: Lunch?.")
        self.assertIn("Are you free at noon?", latest.show)
        self.assertTrue(all(self.imap.readonly), "every mailbox is opened read-only")

    def test_sending_needs_permission_a_yes_and_stays_within_the_limit(self) -> None:
        self.assertIn("only allowed to read", self.say("email Sam saying see you at noon").say)
        self.allow("send")
        question = self.say("email Sam saying see you at noon")
        self.assertIn("sam@example.com", question.say)
        self.assertEqual(self.smtp.sent, [], "nothing is sent before the yes")
        self.assertEqual(self.say("yes").say, "Sent to Sam Lee.")
        (sent,) = self.smtp.sent
        self.assertEqual((sent["To"], sent.get_content().strip()), ("sam@example.com", "see you at noon"))
        self.assertIn("today's limit of 1", self.say("email Sam saying one more thing").say)
        self.assertIn("don't have Nobody", self.say("email Nobody saying hi").say)

    def test_draft_permission_saves_drafts_instead_of_sending(self) -> None:
        self.allow("draft")
        self.assertEqual(self.say("email Sam saying draft this please").say,
                         "I saved a draft to Sam Lee in your Drafts.")
        ((mailbox, message),) = self.imap.appended
        self.assertEqual(mailbox, '"[Gmail]/Drafts"')
        self.assertIn(b"draft this please", message)
        self.assertEqual(self.smtp.sent, [])

    def test_the_calendar_reads_adds_on_its_own_and_asks_when_the_owner_says_to(self) -> None:
        self.assertEqual(self.say("what's on my calendar today").say,
                         "You have 2 events today; the first is Standup at 9:30 AM.")
        self.assertEqual(self.say("add dentist to my calendar tomorrow at 3pm").say, "Added dentist.",
                         "the owner's own words, understood: approved on its own (Q-SAFE1)")
        self.assertEqual(json.loads(self.calls.read_text()), ["dentist", "2026-12-20 15:00", "2026-12-20 16:00", ""])
        self.assertEqual(self.say("always check with me before adding events").say,
                         "From now on, check with you before adding calendar events. Should I go ahead?")
        self.assertEqual(self.say("yes").say, "Okay: I'll check with you before adding calendar events.")
        self.assertEqual(self.say("add lunch to my calendar tomorrow at noon").say,
                         "Add \"lunch\" on Sunday, December 20 at 12:00 PM? I'm asking because you asked me to check "
                         "before adding calendar events. Should I go ahead?")
        self.calls.unlink()
        self.assertEqual(self.say("yes").say, "Added lunch.")
        self.assertEqual(json.loads(self.calls.read_text())[0], "lunch")
        self.assertIn("When should it be?", self.say("add the party to my calendar sometime").say)


class WhenTests(unittest.TestCase):
    def test_common_phrasings_and_refusing_to_guess(self) -> None:
        saturday = datetime(2026, 12, 19, 10, 0)
        for said, begins, minutes in (("tomorrow at 3pm", datetime(2026, 12, 20, 15), 60),
                                     ("on Friday at 10:30 for 2 hours", datetime(2026, 12, 25, 10, 30), 120),
                                     ("next Monday at 9am for 30 minutes", datetime(2026, 12, 21, 9), 30),
                                     ("December 24 at noon", datetime(2026, 12, 24, 12), 60),
                                     ("today at 5", datetime(2026, 12, 19, 17), 60)):
            with self.subTest(said=said):
                span = parse_when(said, saturday)
                assert span is not None
                self.assertEqual((span[0], (span[1] - span[0]).seconds // 60), (begins, minutes))
        for said in ("sometime soon", "today at 25", "February 30 at 3pm"):
            with self.subTest(said=said):
                self.assertIsNone(parse_when(said, saturday))
