"""Verification codes from the owner's email, read by code alone (FR-G7).

Why: some sites email a one-time code during sign-up or sign-in. The applier reads it and types it, so the owner
needn't, but a code is a credential: it is handled only here, and never goes to a model (the module imports nothing
that talks to one; a test checks that).

Guarantees:
- Only messages from known ATS sender domains (or their subdomains) count, and only messages received after the code
  was requested.
- A code is a run of 4 to 8 digits (``123 456`` and ``123-456`` are joined), or 6 to 8 capital letters and digits with
  at least one digit, within a few words of a word such as "code", "verification", or "passcode", in the same line.
  Dates, times, prices, and phone numbers are never taken for codes.
- When a message holds two different codes, nothing is guessed: ``None`` is returned and the owner is asked
  (NFR-3.3). The newest qualifying message wins.

Readers (FR-G7): ``imap_messages`` opens the mailbox read-only and fetches with ``BODY.PEEK``, so nothing is marked
read; ``messages_db`` opens macOS Messages' database in SQLite's read-only mode (it needs Full Disk Access), and a
text qualifies only when it names a known ATS, since texts come from phone numbers rather than domains;
``webmail_messages`` searches the Gmail tab of the applier's own browser for known senders after the request time.
``wait_for_code`` polls every source until one yields a code or the time runs out.

Security assumptions: sender addresses can be forged; the domain rule narrows what is read, and the owner's mail
provider's spam and DMARC checks do the rest. The IMAP, Gmail-tab, and Messages readers that supply messages are
separate adapters.
"""

from __future__ import annotations

import contextlib
import imaplib
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from playwright.sync_api import Error as PlaywrightError

from .discovery import html_to_text

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger(__name__)


DEFAULT_SENDERS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkday.com", "myworkdayjobs.com", "workday.com")
_TRIGGERS = frozenset({"code", "codes", "passcode", "otp", "pin", "verification", "verify", "one-time", "2fa", "mfa"})
_CANDIDATE = re.compile(
    r"(?<![\w$#/.:,-])(?<!\d )(?P<code>\d{3}[ -]\d{3}|\d{4,8}|(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,8})"
    r"(?![\w%/:]|[.,-]\d| \d)"
)
_WORD = re.compile(r"[A-Za-z0-9-]+")
_WINDOW = 6


@dataclass(frozen=True)
class Message:
    sender: str
    subject: str
    body: str
    received: datetime


def sender_domain(sender: str) -> str:
    address = parseaddr(sender)[1]
    return address.rpartition("@")[2].lower().strip(".") if "@" in address else ""


def from_known_sender(sender: str, domains: Sequence[str] = DEFAULT_SENDERS) -> bool:
    domain = sender_domain(sender)
    return any(domain == known or domain.endswith(f".{known}") for known in domains)


def extract_code(text: str) -> str | None:
    """The one code in ``text``, or ``None`` when there's none or more than one."""
    found: set[str] = set()
    for line in text.splitlines():
        for match in _CANDIDATE.finditer(line):
            before = _WORD.findall(line[: match.start()])[-_WINDOW:]
            after = _WORD.findall(line[match.end() :])[:_WINDOW]
            if any(word.lower() in _TRIGGERS for word in (*before, *after)):
                found.add(re.sub(r"[ -]", "", match.group("code")))
    return found.pop() if len(found) == 1 else None


def find_code(
    messages: Iterable[Message], *, since: datetime, domains: Sequence[str] = DEFAULT_SENDERS
) -> str | None:
    """The code from the newest message from a known ATS sender received after ``since``."""
    eligible = [message for message in messages
                if message.received > since and from_known_sender(message.sender, domains)]
    for message in sorted(eligible, key=lambda item: item.received, reverse=True):
        code = extract_code(f"{message.subject}\n{message.body}")
        if code is not None:
            return code
    return None


class CodeSourceError(RuntimeError):
    """A source of codes couldn't be read; the message says how to fix it."""


APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
MESSAGES_DB = Path.home() / "Library" / "Messages" / "chat.db"
GMAIL_SEARCH = "https://mail.google.com/mail/u/0/#search/"
_ATS_NAMES = {"myworkdayjobs": "workday", "myworkday": "workday", "ashbyhq": "ashby"}


def imap_messages(*, host: str, user: str, password: str, since: datetime, mailbox: str = "INBOX",
                  connect: Callable[[str], Any] = imaplib.IMAP4_SSL, limit: int = 30) -> list[Message]:
    """Recent messages from ``mailbox``, newest first; the mailbox is opened read-only."""
    try:
        client = connect(host)
    except OSError as exc:
        raise CodeSourceError(f"The mail server {host} couldn't be reached ({exc}).") from None
    try:
        client.login(user, password)
        status, _data = client.select(f'"{mailbox}"', readonly=True)
        if status != "OK":
            raise CodeSourceError(f"The mailbox {mailbox!r} couldn't be opened; check its name.")
        status, found = client.search(None, "SINCE", since.strftime("%d-%b-%Y"))
        ids = found[0].split()[-limit:] if status == "OK" and found and found[0] else []
        messages = []
        for message_id in reversed(ids):
            status, parts = client.fetch(message_id, "(BODY.PEEK[])")
            raw = next((part[1] for part in parts or () if isinstance(part, tuple)), b"")
            if status == "OK" and raw:
                messages.append(_parse_email(raw))
        return messages
    except imaplib.IMAP4.error as exc:
        raise CodeSourceError(f"The mailbox at {host} refused the sign-in or a request ({exc}).") from None
    finally:
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            client.logout()


def messages_db(*, since: datetime, path: Path = MESSAGES_DB, limit: int = 50) -> list[Message]:
    """Recent texts received in macOS Messages, newest first, read without changing anything."""
    try:
        connection = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
    except sqlite3.Error:
        raise CodeSourceError("Messages couldn't be read. Give the assistant Full Disk Access in System Settings > "
                              "Privacy & Security.") from None
    try:
        rows = connection.execute(
            "SELECT message.text, message.attributedBody, message.date, handle.id FROM message "
            "LEFT JOIN handle ON message.handle_id = handle.ROWID WHERE message.is_from_me = 0 AND message.date > ? "
            "ORDER BY message.date DESC LIMIT ?", (int((since - APPLE_EPOCH).total_seconds() * 1e9), limit)).fetchall()
    except sqlite3.Error:
        raise CodeSourceError("Messages couldn't be read. Give the assistant Full Disk Access in System Settings > "
                              "Privacy & Security.") from None
    finally:
        connection.close()
    return [Message(str(sender or ""), "", text or _attributed_text(blob),
                    APPLE_EPOCH + timedelta(microseconds=int(stamp) / 1000)) for text, blob, stamp, sender in rows]


def find_text_code(messages: Iterable[Message], *, since: datetime,
                   domains: Sequence[str] = DEFAULT_SENDERS) -> str | None:
    """The code from the newest text received after ``since`` that names a known ATS."""
    names = {_ATS_NAMES.get(domain.split(".")[0], domain.split(".")[0]) for domain in domains}
    for message in sorted(messages, key=lambda m: m.received, reverse=True):
        if message.received > since and any(name in message.body.lower() for name in names):
            code = extract_code(message.body)
            if code:
                return code
    return None


def webmail_messages(page: Page, *, since: datetime, domains: Sequence[str] = DEFAULT_SENDERS,
                     url: str = GMAIL_SEARCH, timeout: float = 15) -> list[Message]:
    """Messages from known senders after ``since``, read from the Gmail tab of the applier's browser."""
    query = f"from:({' OR '.join(domains)}) after:{int(since.timestamp())}"
    page.goto(url + quote(query, safe=""))
    rows = page.locator("tr.zA")
    try:
        rows.first.wait_for(timeout=timeout * 1000)
    except PlaywrightError:
        return []
    now = datetime.now(UTC)
    found = []
    for index in range(min(rows.count(), 20)):
        row = rows.nth(index)
        sender = row.locator("span[email]").first.get_attribute("email") if row.locator("span[email]").count() else ""
        subject = row.locator(".bog").first.inner_text() if row.locator(".bog").count() else ""
        snippet = row.locator(".y2").first.inner_text() if row.locator(".y2").count() else ""
        found.append(Message(sender or "", subject, f"{subject} {snippet}", now))
    return found


def wait_for_code(sources: Sequence[Callable[[datetime], str | None]], *, since: datetime, timeout: float = 180,
                  every: float = 10, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> str | None:
    """Poll every source until one yields a code sent after ``since``; ``None`` when time runs out."""
    deadline = clock() + timeout
    failing: set[int] = set()
    while True:
        for index, source in enumerate(sources):
            try:
                code = source(since)
            except CodeSourceError as exc:
                if index not in failing:
                    log.warning("A verification code source failed: %s", exc)
                    failing.add(index)
                continue
            if code:
                return code
        if clock() >= deadline:
            return None
        sleep(every)


def _parse_email(raw: bytes) -> Message:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = parseaddr(str(message.get("From", "")))[1]
    try:
        received = parsedate_to_datetime(str(message.get("Date", "")))
    except (TypeError, ValueError):
        received = datetime.now(UTC)
    if received.tzinfo is None:
        received = received.replace(tzinfo=UTC)
    part = message.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part is not None else ""
    if part is not None and part.get_content_type() == "text/html":
        body = html_to_text(body)
    return Message(sender, str(message.get("Subject", "")), str(body), received)


def _attributed_text(blob: bytes | None) -> str:
    """The text inside newer macOS Messages' ``attributedBody`` (a serialized NSAttributedString)."""
    if not blob or b"NSString" not in blob:
        return ""
    rest = blob.split(b"NSString", 1)[1][5:]
    try:
        length, start = (int.from_bytes(rest[1:3], "little"), 3) if rest[0] == 0x81 else (rest[0], 1)
        return rest[start : start + length].decode("utf-8", "replace")
    except IndexError:
        return ""
