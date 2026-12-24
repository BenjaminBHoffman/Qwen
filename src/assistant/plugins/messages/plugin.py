"""Text messages through the Mac's Messages app (``plugins: [messages]``; settings in ``config/messages.yaml``).

Guarantees:
- Sending is off until ``permission: send``, goes through the gatekeeper (``message.send``: asked by default, with a
  daily limit), and only to a contact or a number said out loud; the text is the owner's own words.
- Reading uses the Messages database read-only (it needs Full Disk Access), and message text is untrusted data:
  shown, never followed.
- The text and the recipient reach AppleScript as arguments, never as script source, so nothing in them can run.
"""

from __future__ import annotations

import contextlib
import sqlite3
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ...core.contacts import Contact, ContactsError
from ...core.gate import Outbound, OutboundFailed, through
from ...core.plugin import Action, Check, Plugin, PluginContext, Reply, Result, Setup
from ...core.plugin_config import load_section
from ...core.settings import ConfigError

APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
SEND = '''on run argv
  tell application "Messages"
    if (item 3 of argv) is "SMS" then
      set theService to 1st account whose service type = SMS
    else
      set theService to 1st account whose service type = iMessage
    end if
    send (item 2 of argv) to participant (item 1 of argv) of theService
  end tell
  return "ok"
end run
'''


class MessagesSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    permission: Literal["read", "send"] = "read"
    service: Literal["iMessage", "SMS"] = "iMessage"
    hours: int = 24


TEMPLATE = """\
# Text messages through the Messages app. Reading needs Full Disk Access for the app running the assistant.
permission: read          # read, or send
service: iMessage         # iMessage, or SMS (which needs Text Message Forwarding from your iPhone)
hours: 24                 # how far back "read my texts" looks
"""


@dataclass(frozen=True)
class Text:
    sender: str
    text: str
    when: datetime


class MessagesPlugin(Plugin):
    name = "messages"
    title = "Messages"

    def __init__(self, ctx: PluginContext, *, osascript: str = "osascript", database: Path = CHAT_DB) -> None:
        super().__init__(ctx)
        self.path = Path(ctx.home) / "config" / "messages.yaml"
        self._ensure()
        self.osascript, self.database = osascript, database

    def _ensure(self) -> None:
        """Write the settings file from its template now, so the owner can edit it before first use."""
        with contextlib.suppress(ConfigError):
            self.settings()

    def settings(self) -> MessagesSettings:
        return load_section(self.path, MessagesSettings, TEMPLATE)

    def actions(self) -> list[Action]:
        return [
            Action("send", "Text someone (to) in the owner's own words (body)", slots=("to", "body", "rest"),
                   run=self._send,
                   quick=(r"(?:send an? )?(?:text|message|imessage) (?:to )?(?P<to>.+?),? (?:saying|that says|to say) "
                          r"(?P<body>.+)", r"text (?P<rest>.+)")),
            Action("read", "Read recent texts", lookup=True, run=self._read,
                   quick=(r"(?:read|check) (?:my )?(?:texts|text messages|messages|imessages)",
                          r"any new (?:texts|messages)")),
        ]

    def help(self) -> str:
        return "Say \"text Mom I'm running late\" or \"read my texts\"."

    def setup(self) -> Setup:
        return Setup(
            "Qwen reads your texts from the Messages app's own database, which macOS keeps private: give the Qwen app "
            "Full Disk Access (or, without the app, the Python that runs Qwen), then restart Qwen from the app's "
            "Settings. Sending goes through the Messages app, which macOS asks you to allow once; it's off until "
            "permission is send in config/messages.yaml, and asks you first by default.",
            links=(("Full Disk Access", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"),
                   ("Automation", "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation")))

    def doctor(self) -> list[Check]:
        try:
            sqlite3.connect(f"file:{self.database}?mode=ro", uri=True).execute("SELECT 1 FROM message LIMIT 1")
            readable = True
        except sqlite3.Error:
            readable = False
        return [Check("messages database", readable, "readable" if readable else "not readable",
                      "Give the app running the assistant Full Disk Access in System Settings > Privacy & Security.")]

    def recent(self) -> list[Text]:
        since = datetime.now(UTC) - timedelta(hours=self.settings().hours)
        query = ("SELECT message.date, message.text, message.attributedBody, handle.id FROM message LEFT JOIN handle "
                 "ON message.handle_id = handle.ROWID WHERE message.is_from_me = 0 AND message.date > ? "
                 "ORDER BY message.date DESC LIMIT 20")
        stamp = int((since - APPLE_EPOCH).total_seconds() * 1_000_000_000)
        with sqlite3.connect(f"file:{self.database}?mode=ro", uri=True) as db:
            rows = db.execute(query, (stamp,)).fetchall()
        return [Text(str(handle or "someone"), " ".join((text or _attributed(body)).split()),
                     APPLE_EPOCH + timedelta(seconds=date / 1_000_000_000))
                for date, text, body, handle in rows if (text or body)]

    def _read(self, _slots: Mapping[str, str]) -> Result:
        try:
            texts = self.recent()
        except sqlite3.Error:
            return Reply("I can't read your messages yet: give the app running the assistant Full Disk Access in "
                         "System Settings > Privacy & Security.")
        if not texts:
            return Reply(f"No new texts in the last {self.settings().hours} hours.")
        names = [self._who(t.sender) for t in texts]
        return Reply(f"You have {len(texts)} text{'s' if len(texts) != 1 else ''}; the latest is from {names[0]}.",
                     "\n".join(f"- **{name}** ({t.when.astimezone():%a %H:%M}): {t.text}"
                               for name, t in zip(names, texts, strict=True)))

    def _send(self, slots: Mapping[str, str]) -> Result:
        settings = self.settings()
        if settings.permission != "send":
            return Reply("I'm only allowed to read your texts; set permission to send in config/messages.yaml.")
        try:
            contact, body = self._split(slots)
        except ContactsError as exc:
            return Reply(str(exc))
        if not body:
            return Reply(f"What should I text {contact.name}?", follow_up=True)
        known = self.ctx.contacts is not None and self.ctx.contacts.knows(contact)
        outbound = Outbound("message.send", contact.phone or contact.email, f"text {contact.name}", person=contact.name,
                            known=known)

        def send() -> Reply:
            done = subprocess.run([self.osascript, "-", contact.phone or contact.email, body, settings.service],
                                  input=SEND, capture_output=True, text=True, timeout=60, check=False)
            if done.returncode != 0:
                raise OutboundFailed("Messages refused to send; allow the assistant to control Messages in System "
                                     "Settings > Privacy & Security > Automation.")
            self.ctx.log.record(self.name, "sent")
            return Reply(f"Sent to {contact.name}.")

        return through(self.ctx.gate, outbound, f"Text {contact.name} at {contact.phone or contact.email}: \"{body}\"",
                       send)

    def _split(self, slots: Mapping[str, str]) -> tuple[Contact, str]:
        if self.ctx.contacts is None:
            raise ContactsError("Contacts aren't available.")
        if "rest" not in slots:
            contact = self.ctx.contacts.find(slots.get("to", ""))
            body = slots.get("body", "").strip()
        else:
            words = slots["rest"].split()
            contact, body = None, ""
            for size in range(min(3, len(words) - 1), 0, -1):
                try:
                    contact = self.ctx.contacts.find(" ".join(words[:size]))
                except ContactsError:
                    continue
                body = " ".join(words[size:])
                break
            if contact is None:
                raise ContactsError(f"I don't know who \"{' '.join(words[:2])}\" is; add them to your contacts.")
        if not (contact.phone or contact.email):
            raise ContactsError(f"I don't have a number for {contact.name}.")
        return contact, body

    def _who(self, handle: str) -> str:
        return self.ctx.contacts.name_for(handle) if self.ctx.contacts else handle


def _attributed(blob: bytes | None) -> str:
    """The text inside a Messages ``attributedBody`` (a typedstream archive of an NSAttributedString)."""
    if not blob or (marker := blob.find(b"NSString")) < 0 or (plus := blob.find(b"\x01+", marker)) < 0:
        return ""
    data = blob[plus + 2 :]
    length, start = (int.from_bytes(data[1:3], "little"), 3) if data[:1] == b"\x81" else (data[0], 1)
    return data[start : start + length].decode("utf-8", errors="replace")
