"""Where verification codes come from, site accounts, and the Lever and Ashby specifics (FR-G7, FR-G8, FR-G15)."""

from __future__ import annotations

import hashlib
import imaplib
import sqlite3
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any

from assistant.plugins.jobs.accounts import SYMBOLS, Accounts, generate_password, may_create_workday_account
from assistant.plugins.jobs.adapters.ashby import AshbyAdapter
from assistant.plugins.jobs.adapters.lever import LeverAdapter
from assistant.plugins.jobs.codes import (
    APPLE_EPOCH,
    CodeSourceError,
    find_code,
    find_text_code,
    imap_messages,
    messages_db,
    wait_for_code,
)
from tests.helpers import TempDirTestCase

SINCE = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def email(sender: str, subject: str, body: str, when: datetime) -> bytes:
    message = EmailMessage()
    message["From"], message["Subject"] = sender, subject
    message["Date"] = when.strftime("%a, %d %b %Y %H:%M:%S +0000")
    message.set_content(body)
    return bytes(message)


class FakeImap:
    def __init__(self, messages: list[bytes], *, refuse: bool = False) -> None:
        self.messages, self.refuse = messages, refuse
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, host: str) -> FakeImap:
        self.calls.append(("connect", host))
        return self

    def login(self, user: str, password: str) -> None:
        if self.refuse:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        self.calls.append(("login", user))

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
        self.calls.append(("search", *criteria))
        return "OK", [b" ".join(str(n + 1).encode() for n in range(len(self.messages)))]

    def fetch(self, message_id: bytes, parts: str) -> tuple[str, list[Any]]:
        self.calls.append(("fetch", parts))
        return "OK", [(b"header", self.messages[int(message_id) - 1]), b")"]

    def logout(self) -> None:
        self.calls.append(("logout",))


class ImapTests(TempDirTestCase):
    def test_the_mailbox_is_read_only_and_only_new_codes_from_known_senders_count(self) -> None:
        fake = FakeImap([
            email("Greenhouse <no-reply@us.greenhouse-mail.io>", "Code", "Your code is 111111", SINCE + timedelta(1)),
            email("Workday <noreply@myworkday.com>", "Verify", "Your verification code is 482913",
                  SINCE - timedelta(1)),
            email("Workday <noreply@myworkday.com>", "Verify", "Your verification code is 739204",
                  SINCE + timedelta(minutes=2)),
        ])
        messages = imap_messages(host="imap.example.com", user="me@example.com", password="pw", since=SINCE,
                                 connect=fake)
        self.assertIn(("select", '"INBOX"', True), fake.calls)
        self.assertIn(("fetch", "(BODY.PEEK[])"), fake.calls)
        self.assertEqual(fake.calls[-1], ("logout",))
        self.assertEqual(find_code(messages, since=SINCE), "739204")

    def test_a_refused_sign_in_is_a_plain_error(self) -> None:
        with self.assertRaises(CodeSourceError) as caught:
            imap_messages(host="imap.example.com", user="me", password="pw", since=SINCE, connect=FakeImap([],
                                                                                                         refuse=True))
        self.assertIn("refused the sign-in", str(caught.exception))


class MessagesTests(TempDirTestCase):
    def test_texts_are_read_without_changes_and_must_name_an_ats(self) -> None:
        path = self.tmp / "chat.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT)")
            db.execute("CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, attributedBody BLOB, date INTEGER, "
                       "handle_id INTEGER, is_from_me INTEGER)")
            db.execute("INSERT INTO handle VALUES (1, '+15550100000'), (2, '22395')")
            stamp = lambda when: int((when - APPLE_EPOCH).total_seconds() * 1e9)  # noqa: E731
            text = b"Your Workday code is 248135"
            blob = (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
                    b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
                    + bytes([len(text)]) + text)
            insert = "INSERT INTO message (text, attributedBody, date, handle_id, is_from_me) VALUES (?,?,?,?,?)"
            db.executemany(insert, [
                ("Your bank code is 555555", None, stamp(SINCE + timedelta(minutes=5)), 1, 0),
                (None, blob, stamp(SINCE + timedelta(minutes=3)), 2, 0),
                ("Workday code 999999", None, stamp(SINCE - timedelta(hours=1)), 2, 0),
                ("Workday code 777777", None, stamp(SINCE + timedelta(minutes=9)), 2, 1),
            ])
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        texts = messages_db(since=SINCE, path=path)
        self.assertEqual([m.body for m in texts], ["Your bank code is 555555", "Your Workday code is 248135"])
        self.assertEqual(find_text_code(texts, since=SINCE), "248135")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_without_access_it_says_how_to_grant_it(self) -> None:
        with self.assertRaises(CodeSourceError) as caught:
            messages_db(since=SINCE, path=self.tmp / "missing" / "chat.db")
        self.assertIn("Full Disk Access", str(caught.exception))


class WaitingTests(TempDirTestCase):
    def test_sources_are_polled_until_one_has_a_code_and_a_broken_one_is_reported_once(self) -> None:
        answers = iter([None, None, "246810"])
        now = [0.0]

        def broken(_since: datetime) -> str | None:
            raise CodeSourceError("down")

        with self.assertLogs("assistant.plugins.jobs.codes", level="WARNING") as logs:
            code = wait_for_code([broken, lambda _since: next(answers)], since=SINCE, timeout=60, every=10,
                                 sleep=lambda seconds: now.__setitem__(0, now[0] + seconds), clock=lambda: now[0])
        self.assertEqual((code, len(logs.output)), ("246810", 1))
        advance = lambda seconds: now.__setitem__(0, now[0] + seconds)  # noqa: E731
        self.assertIsNone(wait_for_code([lambda _since: None], since=SINCE, timeout=20, every=10, sleep=advance,
                                        clock=lambda: now[0]))


class AccountTests(TempDirTestCase):
    def test_passwords_are_generated_once_per_site_and_kept(self) -> None:
        store: dict[tuple[str, str], str] = {}

        class Fake:
            def get_password(self, service: str, username: str) -> str | None:
                return store.get((service, username))

            def set_password(self, service: str, username: str, password: str) -> None:
                store[(service, username)] = password

        accounts = Accounts(Fake())
        self.assertIsNone(accounts.password("acme.wd5.myworkdayjobs.com", "me@example.com"))
        made = accounts.password("acme.wd5.myworkdayjobs.com", "me@example.com", create=True)
        self.assertEqual(accounts.password("acme.wd5.myworkdayjobs.com", "me@example.com", create=True), made)
        self.assertEqual(list(store), [("jobagent:acme.wd5.myworkdayjobs.com", "me@example.com")])
        store[("jobagent:imap", "me@example.com")] = "app-password"
        self.assertEqual(accounts.imap_password("me@example.com"), "app-password")
        passwords = {generate_password() for _ in range(20)}
        self.assertEqual(len(passwords), 20)
        for password in passwords:
            self.assertEqual(len(password), 20)
            self.assertTrue(any(c.islower() for c in password) and any(c.isupper() for c in password))
            self.assertTrue(any(c.isdigit() for c in password) and any(c in SYMBOLS for c in password))

    def test_workday_accounts_need_the_recorded_consent(self) -> None:
        self.assertTrue(may_create_workday_account({"consents": {"privacy_notice": True}}))
        for profile in ({}, {"consents": {"privacy_notice": "yes"}}, {"consents": {"privacy_notice": False}}):
            self.assertFalse(may_create_workday_account(profile))


class FakePage:
    def __init__(self, url: str = "", body: str = "") -> None:
        self.url, self.body, self.visited = url, body, []

    def goto(self, url: str, **_options: Any) -> None:
        self.visited.append(url)

    def locator(self, _selector: str) -> FakePage:
        return self

    @property
    def first(self) -> FakePage:
        return self

    def wait_for(self, **_options: Any) -> None:
        return None

    def click(self) -> None:
        return None

    def inner_text(self, _selector: str, **_options: Any) -> str:
        return self.body

    def all_inner_texts(self) -> list[str]:
        return []

    def wait_for_timeout(self, _ms: float) -> None:
        return None


class AdapterTests(TempDirTestCase):
    def test_lever_and_ashby_open_their_application_pages(self) -> None:
        page = FakePage()
        LeverAdapter().open(page, "https://jobs.lever.co/acme/3f1c?lever-source=x")  # type: ignore[arg-type]
        AshbyAdapter().open(page, "https://jobs.ashbyhq.com/acme/9e2b/")  # type: ignore[arg-type]
        LeverAdapter().open(page, "https://jobs.lever.co/acme/3f1c/apply")  # type: ignore[arg-type]
        self.assertEqual(page.visited, ["https://jobs.lever.co/acme/3f1c/apply",
                                        "https://jobs.ashbyhq.com/acme/9e2b/application",
                                        "https://jobs.lever.co/acme/3f1c/apply"])
        self.assertTrue(LeverAdapter().matches("https://jobs.eu.lever.co/acme/1"))
        self.assertFalse(AshbyAdapter().matches("https://jobs.lever.co/acme/1"))

    def test_levers_thanks_page_counts_by_its_address_and_a_company_page_does_not(self) -> None:
        thanks = FakePage("https://jobs.lever.co/acme/3f1c/thanks", "")
        self.assertTrue(LeverAdapter().submit(thanks, timeout=1).confirmed)  # type: ignore[arg-type]
        elsewhere = FakePage("https://careers.acme.example/welcome", "Welcome to Acme careers")
        self.assertFalse(LeverAdapter().submit(elsewhere, timeout=0.3).confirmed)  # type: ignore[arg-type]
