"""Email over IMAP and SMTP: reading without marking anything read, saving drafts, and sending.

Guarantees: reading selects mailboxes read-only and fetches with ``BODY.PEEK``, so nothing is marked read; the app
password comes from a callable (the Keychain), is used only to log in, and is never logged; connections use TLS;
message text is returned as untrusted data, at most ``MAX_BODY`` characters.
"""

from __future__ import annotations

import contextlib
import email
import email.policy
import imaplib
import re
import smtplib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr, parsedate_to_datetime
from typing import Any

MAX_BODY = 8000


@dataclass(frozen=True)
class Mail:
    uid: str
    sender: str
    address: str
    subject: str
    date: datetime | None
    message_id: str
    body: str
    unread: bool


class MailError(RuntimeError):
    """The mail server refused or couldn't be reached; the message says what to do."""


class Mailbox:
    def __init__(self, *, user: str, password: Callable[[], str], imap_host: str, smtp_host: str, smtp_port: int = 465,
                 imap: Callable[..., Any] = imaplib.IMAP4_SSL, smtp: Callable[..., Any] = smtplib.SMTP_SSL,
                 timeout: float = 30) -> None:
        self.user, self._password = user, password
        self.imap_host, self.smtp_host, self.smtp_port = imap_host, smtp_host, smtp_port
        self._imap, self._smtp, self.timeout = imap, smtp, timeout

    def recent(self, *, mailbox: str = "INBOX", limit: int = 10, unread: bool = False, sender: str = "") -> list[Mail]:
        criteria = ["UNSEEN" if unread else "ALL"] + (["FROM", _quote(sender)] if sender else [])
        with self._session() as client:
            _ok(client.select(_quote(mailbox), readonly=True), f"open {mailbox}")
            found = _ok(client.uid("SEARCH", None, *criteria), "search")
            uids = (found[0] or b"").split()[-limit:]
            mails = []
            for uid in reversed(uids):
                parts = _ok(client.uid("FETCH", uid, "(FLAGS BODY.PEEK[])"), "fetch")
                envelope = next((p for p in parts if isinstance(p, tuple)), None)
                if envelope is not None:
                    mails.append(_parse(uid.decode(), envelope[0], envelope[1]))
            return mails

    def check(self) -> None:
        """Log in and out, to prove the address and the app password work; raises ``MailError`` with the reason."""
        with self._session():
            pass

    def draft(self, message: EmailMessage, mailbox: str) -> None:
        with self._session() as client:
            _ok(client.append(_quote(mailbox), "(\\Draft)", imaplib.Time2Internaldate(time.time()),
                              message.as_bytes()), f"save to {mailbox}")

    def send(self, message: EmailMessage) -> None:
        try:
            with self._smtp(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                server.login(self.user, self._password())
                server.send_message(message)
        except smtplib.SMTPAuthenticationError:
            raise MailError(f"{self.smtp_host} refused the app password; store it again in the Keychain.") from None
        except (OSError, smtplib.SMTPException) as exc:
            raise MailError(f"Sending through {self.smtp_host} failed ({type(exc).__name__}).") from None

    def _session(self) -> Any:
        mailbox = self

        class Session:
            def __enter__(self) -> Any:
                try:
                    self.client = mailbox._imap(mailbox.imap_host, timeout=mailbox.timeout)
                    self.client.login(mailbox.user, mailbox._password())
                except imaplib.IMAP4.error:
                    raise MailError(f"{mailbox.imap_host} refused the login; check the app password.") from None
                except OSError as exc:
                    raise MailError(f"I couldn't reach {mailbox.imap_host} ({type(exc).__name__}).") from None
                return self.client

            def __exit__(self, *exc: object) -> None:
                with contextlib.suppress(OSError, imaplib.IMAP4.error):
                    self.client.logout()

        return Session()


def compose(*, sender: str, to: str, subject: str, body: str, name: str = "", signature: str = "") -> EmailMessage:
    message = EmailMessage()
    message["From"] = formataddr((name, sender)) if name else sender
    message["To"] = to
    message["Subject"] = " ".join(subject.split())[:200]
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message.set_content(body.rstrip() + (f"\n\n{signature.strip()}\n" if signature.strip() else "\n"))
    return message


def _parse(uid: str, header: bytes, raw: bytes) -> Mail:
    parsed = email.message_from_bytes(raw, policy=email.policy.default)
    name, address = parseaddr(str(parsed.get("From", "")))
    try:
        when = parsedate_to_datetime(str(parsed.get("Date")))
    except (TypeError, ValueError):
        when = None
    part = parsed.get_body(preferencelist=("plain", "html"))
    text = part.get_content() if part is not None else ""
    if part is not None and part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    return Mail(uid, name or address, address, str(parsed.get("Subject", "")), when,
                str(parsed.get("Message-ID", "")), " ".join(text.split())[:MAX_BODY],
                b"\\Seen" not in header)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ok(result: tuple[str, Any], what: str) -> Any:
    status, data = result
    if status != "OK":
        raise MailError(f"The mail server wouldn't {what}.")
    return data
