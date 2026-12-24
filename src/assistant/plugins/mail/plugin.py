"""Email and calendar (``plugins: [mail]``; settings in ``config/mail.yaml``).

Email: check for unread mail, read the latest from someone, send, and draft, within the owner's permission (read,
draft, or send). Calendar: hear what's on, and add events, through the Mac's Calendar app.

Guarantees:
- Sending goes through the gatekeeper (``email.send``: asked by default, with a daily limit) to a contact or an address
  said out loud, never a guess; what's sent is the owner's own words, unless they asked for a draft.
- Mail is read by code, and only the local model ever reads it or writes drafts (``model``, no cloud fallback).
- Message text from the mail server is untrusted: it's shown, never followed, and never put in another prompt.
- Reading never marks anything read; the app password comes from the Keychain.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from ...core.contacts import ContactsError
from ...core.gate import Outbound, OutboundFailed, through
from ...core.llm import LLMError
from ...core.mailbox import Mailbox, MailError, compose
from ...core.plugin import (
    Action,
    BriefSection,
    Check,
    Plugin,
    PluginContext,
    Reply,
    Result,
    Setup,
    SetupError,
    SetupField,
)
from ...core.plugin_config import load_section
from ...core.settings import ConfigError
from ...core.when import parse_when
from ...core.yamledit import set_scalar
from .calendar import CalendarError, MacCalendar

_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmailSettings(Section):
    user: str = ""
    name: str = ""
    imap_host: str = "imap.gmail.com"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    keychain: str = "jobagent:imap"
    drafts: str = "[Gmail]/Drafts"
    permission: Literal["read", "draft", "send"] = "read"
    signature: str = ""


class CalendarSettings(Section):
    enabled: bool = True
    calendar: str = ""
    permission: Literal["read", "add"] = "add"


class MailSettings(Section):
    email: EmailSettings = EmailSettings()
    calendar: CalendarSettings = CalendarSettings()
    model: str = "local/qwen4"


TEMPLATE = """\
# Email and calendar. The app password lives in the Keychain, as for the job applier:
#   security add-generic-password -s jobagent:imap -a you@example.com -w
email:
  user: ""                     # your address; empty turns email off
  name: ""                     # the name your emails come from
  imap_host: imap.gmail.com
  smtp_host: smtp.gmail.com
  smtp_port: 465
  keychain: jobagent:imap      # the Keychain item with the app password
  drafts: "[Gmail]/Drafts"
  permission: read             # read, draft, or send: how far the assistant may go with your mail
  signature: ""
calendar:
  enabled: true                # the Calendar app on this Mac, with every account it syncs
  calendar: ""                 # where new events go; empty means the first one you can write to
  permission: add              # read, or add
model: local/qwen4             # reads mail and writes drafts; local only, so mail never leaves the Mac
"""
DRAFT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["subject", "body"],
                "properties": {"subject": {"type": "string"}, "body": {"type": "string"}}}
DRAFT_RULES = """\
You write a short, friendly email for the owner from their request, in their voice. Return a subject and a body
without a greeting line's placeholder or a signature. Never invent facts, dates, or promises they didn't ask for."""


class MailPlugin(Plugin):
    name = "mail"
    title = "Email and calendar"

    def __init__(self, ctx: PluginContext, *, mailbox: Mailbox | None = None, calendar: MacCalendar | None = None,
                 clock: type[datetime] = datetime, keychain: Any = None, imap: Any = None) -> None:
        super().__init__(ctx)
        self.path = Path(ctx.home) / "config" / "mail.yaml"
        self._ensure()
        self._mailbox, self._calendar, self._clock = mailbox, calendar, clock
        self._keychain, self._imap = keychain, imap

    def _ensure(self) -> None:
        """Write the settings file from its template now, so the owner can edit it before first use."""
        with contextlib.suppress(ConfigError):
            self.settings()

    def settings(self) -> MailSettings:
        return load_section(self.path, MailSettings, TEMPLATE)

    def actions(self) -> list[Action]:
        return [
            Action("inbox", "Check for unread email", lookup=True, run=self._inbox,
                   quick=(r"(?:check|read) (?:my )?(?:e-?mails?|inbox)", r"(?:do i have )?any new e-?mails?",
                          r"what'?s (?:new )?in my inbox")),
            Action("read", "Read the latest email from someone", lookup=True, slots=("sender",), run=self._read,
                   quick=(r"read (?:me )?(?:the |my )?(?:latest |last |newest )?e-?mail from (?P<sender>.+)",)),
            Action("send", "Send an email in the owner's own words", slots=("to", "body"), run=self._send,
                   quick=(r"(?:send an? )?e-?mail (?:to )?(?P<to>.+?),? (?:saying|that says|to say) (?P<body>.+)",)),
            Action("draft", "Draft an email for the owner to send", slots=("to", "about"), run=self._draft,
                   quick=(r"(?:draft|write) an? e-?mail to (?P<to>.+?) about (?P<about>.+)",)),
            Action("agenda", "Say what's on the calendar", lookup=True, slots=("day",), run=self._agenda,
                   quick=(r"what'?s on my (?:calendar|schedule|agenda)(?: for)?(?: (?P<day>today|tomorrow))?",
                          r"what do i have (?P<day>today|tomorrow)")),
            Action("add_event", "Add an event to the calendar", slots=("title", "when"), run=self._add_event,
                   quick=(r"(?:add|put|schedule) (?P<title>.+?) (?:on|to|in) my calendar (?P<when>.+)",)),
        ]

    def help(self) -> str:
        return "Say \"check my email\", \"email Sam saying …\", or \"what's on my calendar today\"."

    def brief(self, since: datetime) -> BriefSection | None:
        settings, lines, said = self.settings(), [], []
        if settings.email.user:
            try:
                unread = self.mailbox().recent(unread=True, limit=20)
                said.append(f"{len(unread)} unread email{'s' if len(unread) != 1 else ''}")
                lines += [f"- **{self._who(m.address, m.sender)}**: {m.subject}" for m in unread[:5]]
            except (MailError, ConfigError):
                pass
        if settings.calendar.enabled:
            try:
                events = self.calendar().events(*self._day("today"))
                said.append(f"{len(events)} event{'s' if len(events) != 1 else ''} today")
                lines += [f"- {e.start:%H:%M} {e.title}" for e in events]
            except CalendarError:
                pass
        return BriefSection("Mail and calendar", "You have " + " and ".join(said) + ".", "\n".join(lines)) \
            if said else None

    def doctor(self) -> list[Check]:
        settings = self.settings()
        checks = [Check("email", bool(settings.email.user), settings.email.user or "off",
                        "Set email.user in config/mail.yaml to use email.")]
        if settings.email.user:
            checks.append(Check("email password", bool(self._password(settings)), "in the Keychain"
                                if self._password(settings) else "missing",
                                f"security add-generic-password -s {settings.email.keychain} -a "
                                f"{settings.email.user} -w"))
        return checks

    def setup(self) -> Setup:
        """Gmail first (Q-PLUG2): the address and an app password, which goes straight into the Keychain once a login
        with it works; and how far Qwen may go with mail and the calendar."""
        settings = self.settings()
        stored = bool(settings.email.user) and bool(self._password(settings))
        return Setup(
            "Qwen reads your email, and drafts or sends it if you let it, through an app password: in your Google "
            "account, under Security, 2-Step Verification, App passwords, make one called Qwen and paste it here. "
            "Qwen signs in with it before keeping it, and keeps it only in the Keychain. Mail stays on this Mac: only "
            "the local model reads it. The calendar is the Calendar app's, with every account it syncs.",
            (SetupField("user", "Gmail address", value=settings.email.user, help="Empty turns email off."),
             SetupField("name", "Your name on emails", value=settings.email.name),
             SetupField("password", "App password", "secret", "stored" if stored else "",
                        help="Sixteen letters from Google; the spaces don't matter."),
             SetupField("permission", "With your email, Qwen may", "choice", settings.email.permission,
                        choices=("read", "draft", "send")),
             SetupField("calendar", "With your calendar, Qwen may", "choice", settings.calendar.permission,
                        choices=("read", "add"))),
            (("Make an app password", "https://myaccount.google.com/apppasswords"),))

    def configure(self, values: Mapping[str, Any]) -> str:
        settings = self.settings()
        user = " ".join(str(values.get("user", settings.email.user) or "").split())
        name = " ".join(str(values.get("name", settings.email.name) or "").split())[:80]
        password = "".join(str(values.get("password") or "").split())
        permission = str(values.get("permission", settings.email.permission))
        calendar = str(values.get("calendar", settings.calendar.permission))
        if user and not _ADDRESS.fullmatch(user):
            raise SetupError(f"{user!r} isn't an email address.")
        if permission not in ("read", "draft", "send") or calendar not in ("read", "add"):
            raise SetupError("Choose read, draft, or send for email, and read or add for the calendar.")
        if password and not user:
            raise SetupError("Fill in the address the app password belongs to.")
        if password:
            trial = Mailbox(user=user, password=lambda: password, imap_host=settings.email.imap_host,
                            smtp_host=settings.email.smtp_host, smtp_port=settings.email.smtp_port,
                            **({"imap": self._imap} if self._imap is not None else {}))
            try:
                trial.check()
            except MailError as exc:
                raise SetupError(f"{exc} Nothing was saved.") from None
            try:
                self._store().set_password(settings.email.keychain, user, password)
            except Exception as exc:
                raise SetupError(f"The Keychain refused the password ({type(exc).__name__}); nothing was saved.") \
                    from None
        for keys, value in ((["email", "user"], user), (["email", "name"], name),
                            (["email", "permission"], permission), (["calendar", "permission"], calendar)):
            set_scalar(self.path, keys, value)
        self.ctx.log.record(self.name, "setup", email=bool(user), password=bool(password))
        if not user:
            return "Email is off; the calendar is set up."
        if password:
            return f"Signed in as {user}, and the app password is in the Keychain. Qwen may {permission} your email."
        if self._password(self.settings()):
            return f"Saved. Qwen may {permission} your email as {user}."
        return f"Saved {user}; add its app password to use email."

    def mailbox(self) -> Mailbox:
        if self._mailbox is not None:
            return self._mailbox
        settings = self.settings().email
        if not settings.user:
            raise ConfigError("Email is off: set email.user in config/mail.yaml.")
        return Mailbox(user=settings.user, password=lambda: self._password(self.settings()) or "",
                       imap_host=settings.imap_host, smtp_host=settings.smtp_host, smtp_port=settings.smtp_port)

    def calendar(self) -> MacCalendar:
        return self._calendar or MacCalendar()

    def _inbox(self, _slots: Mapping[str, str]) -> Result:
        try:
            unread = self.mailbox().recent(unread=True, limit=8)
        except (MailError, ConfigError) as exc:
            return Reply(str(exc))
        if not unread:
            return Reply("You have no unread email.")
        names = [self._who(m.address, m.sender) for m in unread]
        listed = _spoken_list(names[:3] + ([f"{len(names) - 3} more"] if len(names) > 3 else []))
        return Reply(f"You have {len(unread)} unread email{'s' if len(unread) != 1 else ''}, from {listed}.",
                     "\n".join(f"- **{name}**: {m.subject}" for name, m in zip(names, unread, strict=True)))

    def _read(self, slots: Mapping[str, str]) -> Result:
        spoken = slots.get("sender", "")
        try:
            sender = self.ctx.contacts.find(spoken).email or spoken if self.ctx.contacts else spoken
        except ContactsError:
            sender = spoken
        try:
            found = self.mailbox().recent(sender=sender, limit=1)
        except (MailError, ConfigError) as exc:
            return Reply(str(exc))
        if not found:
            return Reply(f"I didn't find an email from {spoken}.")
        mail = found[0]
        when = f", {mail.date:%a %b %d %H:%M}" if mail.date else ""
        return Reply(f"From {self._who(mail.address, mail.sender)}: {mail.subject or 'no subject'}.",
                     f"**{mail.subject or 'No subject'}**\n\nFrom {mail.sender} <{mail.address}>{when}\n\n{mail.body}")

    def _send(self, slots: Mapping[str, str]) -> Result:
        settings = self.settings()
        body = slots.get("body", "").strip()
        if settings.email.permission == "read":
            return Reply("I'm only allowed to read your email; set email.permission to send in config/mail.yaml.")
        try:
            contact = self._recipient(slots.get("to", ""))
        except ContactsError as exc:
            return Reply(str(exc))
        subject = " ".join(body.split()[:8]).rstrip(".,!?") or "A note"
        message = compose(sender=settings.email.user, to=contact.email, subject=subject, body=body,
                          name=settings.email.name, signature=settings.email.signature)
        if settings.email.permission == "draft":
            return self._save_draft(message, contact.name, body)
        preview = body if len(body) <= 140 else body[:137] + "…"
        known = self.ctx.contacts is not None and self.ctx.contacts.knows(contact)
        outbound = Outbound("email.send", contact.email, f"email {contact.name}", person=contact.name, known=known,
                            to_owner=contact.email.casefold() == settings.email.user.casefold())
        return through(self.ctx.gate, outbound, f"Email {contact.name} at {contact.email}: \"{preview}\"",
                       lambda: self._deliver(message, contact.name))

    def _draft(self, slots: Mapping[str, str]) -> Result:
        settings = self.settings()
        if settings.email.permission == "read":
            return Reply("I'm only allowed to read your email; set email.permission to draft in config/mail.yaml.")
        try:
            contact = self._recipient(slots.get("to", ""))
        except ContactsError as exc:
            return Reply(str(exc))
        if self.ctx.llm is None:
            return Reply("Drafting needs the local model.")
        request = f"Write an email to {contact.name} about: {slots.get('about', '')}"
        try:
            written = self.ctx.llm.structured([settings.model], system=DRAFT_RULES, prompt=request,
                                              schema=DRAFT_SCHEMA, parse=dict, step="mail.draft",
                                              max_output_tokens=600)
        except LLMError:
            return Reply("The local model isn't answering, so I couldn't write the draft.")
        message = compose(sender=settings.email.user, to=contact.email, subject=str(written.get("subject", "")),
                          body=str(written.get("body", "")), name=settings.email.name,
                          signature=settings.email.signature)
        return self._save_draft(message, contact.name, str(written.get("body", "")))

    def _save_draft(self, message: object, name: str, body: str) -> Reply:
        outbound = Outbound("email.draft", str(message["To"]), f"draft to {name}")  # type: ignore[index]
        verdict = self.ctx.gate.check(outbound) if self.ctx.gate else None
        if verdict is not None and not verdict.allowed:
            return Reply(verdict.reason)
        try:
            self.mailbox().draft(message, self.settings().email.drafts)  # type: ignore[arg-type]
        except (MailError, ConfigError) as exc:
            return Reply(str(exc))
        if self.ctx.gate:
            self.ctx.gate.done(outbound)
        return Reply(f"I saved a draft to {name} in your Drafts.", body)

    def _deliver(self, message: object, name: str) -> Reply:
        try:
            self.mailbox().send(message)  # type: ignore[arg-type]
        except (MailError, ConfigError) as exc:
            raise OutboundFailed(str(exc)) from None
        self.ctx.log.record(self.name, "sent")
        return Reply(f"Sent to {name}.")

    def _agenda(self, slots: Mapping[str, str]) -> Result:
        day = slots.get("day") or "today"
        try:
            events = self.calendar().events(*self._day(day))
        except CalendarError as exc:
            return Reply(str(exc))
        if not events:
            return Reply(f"Nothing's on your calendar {day}.")
        first = events[0]
        return Reply(f"You have {len(events)} event{'s' if len(events) != 1 else ''} {day}; the first is "
                     f"{first.title} at {first.start:%-I:%M %p}.",
                     "\n".join(f"- **{e.start:%H:%M}\u2013{e.end:%H:%M}** {e.title} ({e.calendar})" for e in events))

    def _add_event(self, slots: Mapping[str, str]) -> Result:
        settings = self.settings().calendar
        if not settings.enabled or settings.permission != "add":
            return Reply("I'm not allowed to add events; set calendar.permission to add in config/mail.yaml.")
        title = " ".join(slots.get("title", "").split()).strip(" .")
        span = parse_when(slots.get("when", ""), self._clock.now().astimezone())
        if not title or span is None:
            return Reply("When should it be? Say something like \"tomorrow at 3pm\".", follow_up=True)
        start, end = span
        outbound = Outbound("calendar.add", "calendar", f"add {title}")

        def add() -> Reply:
            try:
                self.calendar().add(title, start, end, settings.calendar)
            except CalendarError as exc:
                raise OutboundFailed(str(exc)) from None
            return Reply(f"Added {title}.")

        return through(self.ctx.gate, outbound, f"Add \"{title}\" on {start:%A, %B %-d at %-I:%M %p}", add)

    def _recipient(self, spoken: str):  # type: ignore[no-untyped-def]
        if self.ctx.contacts is None:
            raise ContactsError("Contacts aren't available.")
        contact = self.ctx.contacts.find(spoken)
        if not contact.email:
            raise ContactsError(f"I don't have an email address for {contact.name}.")
        return contact

    def _who(self, address: str, fallback: str) -> str:
        name = self.ctx.contacts.name_for(address) if self.ctx.contacts else address
        return name if name != address else (fallback or address)

    def _day(self, day: str) -> tuple[datetime, datetime]:
        today = self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        start = today + timedelta(days=1 if day == "tomorrow" else 0)
        return start, start + timedelta(days=1)

    def _password(self, settings: MailSettings) -> str | None:
        try:
            return self._store().get_password(settings.email.keychain, settings.email.user)
        except Exception:
            return None

    def _store(self) -> Any:
        """The Keychain (through keyring), or the one a test gave."""
        if self._keychain is not None:
            return self._keychain
        import keyring

        return keyring


def _spoken_list(items: list[str]) -> str:
    """"A", "A and B", or "A, B, and C", as it would be said."""
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + f", and {items[-1]}"
