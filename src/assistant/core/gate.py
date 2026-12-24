"""The gatekeeper (Q-SAFE1 to Q-SAFE3; decisions 147 to 150): every outbound action asks it first, and it approves on
its own unless the policy says no, or the owner's rules or its confidence checks say to ask.

Outbound means anything that leaves the Mac or changes something out there: sending an email or a text, adding a
calendar event, submitting a form or signing in, buying, sending a prompt to a cloud image model, or using another
program's tool (an MCP server's). Reading a web page is checked too, but only so blocked sites stay blocked.
The policy is ``gate:`` in ``assistant.yaml``; the owner's spoken rules are in ``data/gate_rules.json``.

Guarantees:
- Some limits hold whatever the confidence: purchases are denied unless the owner takes ``web.purchase`` out of
  ``gate.deny``; blocked hosts are refused; daily limits apply per kind, and reset at midnight.
- Emails to the owner's own address are always approved.
- Reading is different from acting (Q-WEB4): reading a page (``web.navigate``), on any number of sites, never asks
  unless the owner's own rules say to (``gate.ask``, or a spoken rule such as "check with me before visiting sites");
  none of the checks below apply to it. Blocked hosts are still refused.
- Another program's tool whose effects Qwen can't know (``unvetted``: an MCP server's, unless the owner trusts that
  tool) always asks.
- Otherwise Qwen asks when the owner's rules say so (``gate.ask`` by kind; spoken rules by kind, person, or site), or
  when any check the model can't talk its way past holds: the person or site isn't matched exactly (not in the
  contacts); it's the first contact with them (these two only for what reaches a person or a site); the action is a
  step of Qwen's own plan rather than the owner's words;
  the target or the content came from a web page, an email, or a message; or the model's own confidence is under
  ``gate.confidence``. Everything else is approved on its own, announced, and logged.
- A message approved on its own waits ``gate.message_wait_seconds`` first ("Sending to Sam in ten seconds; say stop
  to cancel"), and "stop" cancels it. That notice is said at once, even mid-conversation (Q-NOTE2's exception).
- A background approval is announced as one (Q-NOTE1, Q-NOTE3): said first, then a notification with Approve and
  Decline if it isn't answered; it counts as settled once it leaves the queue, answered or moved to the task queue.
- In the background, asking waits ``gate.approval_minutes`` for an answer in place; with none, the step hands its
  question to the task queue, where the task waits (persisted) and resumes at that step when approved. Within a task,
  an action already carried out isn't carried out again, so neither a late approval nor a crash sends anything twice.
- Every decision and completed action goes into the action log with its kind and target (a host or a domain), never
  its content. The ledger (``data/gate.json``, private) keeps the day's counts, and who has been contacted as hashes.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .actionlog import ActionLog
from .fsutil import PRIVATE, read_json, write_json
from .plugin import Confirm, Reply, Result

LABELS = {
    "email.send": "sending email", "email.draft": "saving email drafts", "message.send": "sending messages",
    "calendar.add": "adding calendar events", "web.navigate": "reading a website", "web.submit": "submitting forms",
    "web.purchase": "buying things", "image.cloud": "making images with a cloud model",
    "mcp.call": "using another program's tools", "mcp.read": "reading through another program's tools",
}
READING = frozenset({"web.navigate", "mcp.read"})
VERBS = {"email.send": "emailing", "message.send": "texting", "calendar.add": "adding calendar events",
         "web.navigate": "visiting sites", "web.submit": "submitting forms", "web.purchase": "buying anything",
         "image.cloud": "making images with a cloud model", "mcp.call": "using another program's tools",
         "*": "doing anything outbound"}
SEEN_MOST, DONE_DAYS = 5000, 7
_HERE = threading.local()
_SPOKEN = {5: "five", 10: "ten", 15: "fifteen", 20: "twenty", 30: "thirty"}


@dataclass(frozen=True)
class Outbound:
    """``person`` is who it's for, as the owner knows them; ``known``, that they're in the contacts, matched exactly;
    ``untrusted``, that the target or the content came from a web page, an email, or a message; ``to_owner``, an
    email to the owner's own address; ``unvetted``, another program's tool, whose effects Qwen can't know."""

    kind: str
    target: str
    summary: str
    person: str = ""
    known: bool = True
    untrusted: bool = False
    to_owner: bool = False
    unvetted: bool = False


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    ask: bool = False
    reason: str = ""


@dataclass(frozen=True)
class Acting:
    """Who asked for the actions running now: the owner's own words (with the brain's confidence when it chose the
    action), or a step of Qwen's plan, with ``task`` naming the task and step."""

    origin: str = "owner"
    confidence: float | None = None
    task: str = ""
    approved: bool = False


@contextmanager
def acting(origin: str = "owner", *, confidence: float | None = None, task: str = "",
           approved: bool = False) -> Iterator[None]:
    """``approved``: the owner already approved this task step (late, from the queue), so it doesn't ask again."""
    previous = getattr(_HERE, "acting", None)
    _HERE.acting = Acting(origin, confidence, task, approved)
    try:
        yield
    finally:
        _HERE.acting = previous


def current() -> Acting:
    return getattr(_HERE, "acting", None) or Acting()


class Declined(RuntimeError):
    """The owner declined, or stopped, an outbound step: the task stops there."""


class OutboundFailed(RuntimeError):
    """An outbound action failed after it was allowed; the message is told to the owner as it is."""


@dataclass(frozen=True)
class Rule:
    """Check with the owner before ``kind`` ("*" for anything), for ``person`` or on ``site`` when given, except for
    anyone (or any site) in ``unless``."""

    kind: str
    person: str = ""
    site: str = ""
    unless: tuple[str, ...] = ()

    def applies(self, outbound: Outbound, host: str) -> bool:
        if self.kind not in ("*", outbound.kind):
            return False
        names = {name.casefold() for name in (outbound.person, host) if name}
        if any(other.casefold() in names for other in self.unless):
            return False
        if self.person and self.person.casefold() != outbound.person.casefold():
            return False
        return not self.site or host == self.site or host.endswith("." + self.site)

    def describe(self) -> str:
        what = VERBS.get(self.kind, self.kind)
        if self.person:
            return f"before {what} {_up(self.person)}"
        if self.site:
            return f"before {what} on {self.site}"
        if self.unless:
            return f"before {what} anyone but {_join([_up(name) for name in self.unless])}"
        return f"before {what}"


class Rules:
    """The owner's spoken rules (``data/gate_rules.json``, private)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def all(self) -> list[Rule]:
        return [Rule(str(item.get("kind", "*")), str(item.get("person", "")), str(item.get("site", "")),
                     tuple(item.get("unless", ()))) for item in read_json(self.path, {}).get("rules", [])]

    def add(self, rule: Rule) -> None:
        self._save([existing for existing in self.all() if existing != rule] + [rule])

    def remove(self, kind: str) -> int:
        rules = self.all()
        kept = [rule for rule in rules if rule.kind != kind]
        self._save(kept)
        return len(rules) - len(kept)

    def discard(self, position: int) -> Rule | None:
        """Remove the rule at ``position`` in ``all()`` (the Mac app's list); ``None`` when there's none there."""
        rules = self.all()
        if not 0 <= position < len(rules):
            return None
        dropped = rules.pop(position)
        self._save(rules)
        return dropped

    def _save(self, rules: Sequence[Rule]) -> None:
        write_json(self.path, {"rules": [{"kind": rule.kind, "person": rule.person, "site": rule.site,
                                          "unless": list(rule.unless)} for rule in rules]}, mode=PRIVATE)


_KINDS = ((r"\btext(?:s|ing)?\b|\bmessag(?:e|es|ing)\b", "message.send"), (r"\be-?mail(?:s|ing)?\b", "email.send"),
          (r"\bcalendar\b|\bevents?\b|\bappointments?\b", "calendar.add"),
          (r"\bsubmit(?:s|ting)?\b|\bforms?\b", "web.submit"),
          (r"\bvisit(?:s|ing)?\b|\b(?:web)?sites?\b", "web.navigate"), (r"\banything\b|\beverything\b", "*"))


def parse_rule(text: str) -> tuple[str, Rule] | None:
    """The owner's rule: ("add", rule) for "always check with me before texting anyone but Mom", ("remove", rule)
    for "stop asking before adding events"; ``None`` when it isn't understood."""
    said = " ".join(text.replace("’", "'").split()).strip(" .!?")
    kind = next((name for pattern, name in _KINDS if re.search(pattern, said, re.IGNORECASE)), None)
    if kind is None:
        return None
    if re.search(r"\b(?:stop|don't|do not|never|no need to) (?:ask|check)|\bdon't need to (?:ask|check)|"
                 r"\bwithout asking\b", said, re.IGNORECASE):
        return "remove", Rule(kind)
    if not re.search(r"\b(?:ask|check)\b", said, re.IGNORECASE):
        return None
    unless: tuple[str, ...] = ()
    found = re.search(r"\b(?:anyone|anybody|everyone|everybody) (?:but|except|other than) (.+)$", said, re.IGNORECASE)
    if found is not None:
        unless, said = tuple(_names(found[1])), said[:found.start()]
    site = ""
    if (found := re.search(r"\b(?:on|at|to) ((?:[a-z0-9-]+\.)+[a-z]{2,})\b", said, re.IGNORECASE)) is not None:
        site = found[1].lower()
    person = ""
    found = re.search(r"\b(?:texting|messaging|e-?mailing|text|message|e-?mail) (?!anyone|anybody|everyone|people)"
                      r"([A-Za-z][A-Za-z' ]*)$", said, re.IGNORECASE)
    if found is not None and not unless and not site and kind in ("email.send", "message.send"):
        person = found[1].strip()
    return "add", Rule(kind, person, site, unless)


class Gatekeeper:
    def __init__(self, policy: Any, ledger: Path, log: ActionLog | None = None,
                 today: Callable[[], date] = date.today) -> None:
        self.policy, self.ledger, self.log, self._today = policy, ledger, log, today
        self.rules: Rules | None = None
        self.approvals: Approvals | None = None
        self.announce: Callable[..., None] | None = None
        self._lock = threading.Lock()
        self._holds: list[threading.Event] = []

    def check(self, outbound: Outbound) -> Verdict:
        label = LABELS.get(outbound.kind, outbound.kind)
        host = _host(outbound)
        if outbound.kind in self.policy.deny:
            verdict = Verdict(False, reason=f"I'm not allowed to do that: {label} is off (gate.deny in "
                                            "assistant.yaml).")
        elif host and any(host == b or host.endswith("." + b) for b in map(str.lower, self.policy.blocked_hosts)):
            verdict = Verdict(False, reason=f"{host} is on your blocked list (gate.blocked_hosts).")
        elif (limit := self.policy.daily.get(outbound.kind)) is not None and self._count(outbound.kind) >= limit:
            verdict = Verdict(False, reason=f"That's today's limit of {limit} for {label}; it resets at midnight.")
        elif outbound.kind == "email.send" and outbound.to_owner:
            verdict = Verdict(True)
        else:
            why = self._why_ask(outbound, host)
            verdict = Verdict(True, ask=bool(why), reason=why)
        if self.log is not None:
            self.log.record("gate", "check", kind=outbound.kind, target=host or _target(outbound.target),
                            verdict="deny" if not verdict.allowed else "ask" if verdict.ask else "allow")
        return verdict

    def done(self, outbound: Outbound, fingerprint: str = "") -> None:
        """Count a completed action, remember its target as contacted, and, in a task, that this step did it."""
        with self._lock:
            data = self._read()
            counts = data["counts"]
            counts[outbound.kind] = counts.get(outbound.kind, 0) + 1
            seen = [key for key in data["seen"] if key != _key(outbound)] + [_key(outbound)]
            done = data["done"]
            if fingerprint:
                done[fingerprint] = datetime.now().astimezone().isoformat(timespec="seconds")
            write_json(self.ledger, {"day": self._today().isoformat(), "counts": counts, "seen": seen[-SEEN_MOST:],
                                     "done": done}, mode=PRIVATE)
        if self.log is not None:
            self.log.record("gate", "done", kind=outbound.kind, target=_target(outbound.target))

    def already(self, fingerprint: str) -> bool:
        with self._lock:
            return fingerprint in self._read()["done"]

    def hold(self, outbound: Outbound, act: Callable[[], Reply]) -> Result:
        """A message approved on its own waits first; "stop" (``stop``) cancels it (Q-SAFE1c)."""
        seconds = float(getattr(self.policy, "message_wait_seconds", 10))
        if seconds <= 0:
            return act()
        cancel = threading.Event()
        with self._lock:
            self._holds.append(cancel)
        who = outbound.person or "them"
        notice = f"Sending to {who} in {_SPOKEN.get(int(seconds), f'{seconds:g}')} seconds; say stop to cancel."

        def finish() -> Reply | None:
            try:
                return None if cancel.wait(seconds) else act()
            finally:
                with self._lock:
                    self._holds.remove(cancel)

        if current().origin == "plan":
            if self.announce is not None:
                self.announce(notice, "", kind="notice")
            reply = finish()
            if reply is None:
                raise Declined(f"You stopped the message to {who}.")
            return reply

        def later() -> None:
            reply = finish()
            if reply is not None and self.announce is not None:
                self.announce(reply.say, reply.show)

        threading.Thread(target=later, name="message wait", daemon=True).start()
        return Reply(notice)

    def stop(self) -> int:
        """Cancel every message still waiting to go; how many were cancelled."""
        with self._lock:
            waiting = [hold for hold in self._holds if not hold.is_set()]
        for hold in waiting:
            hold.set()
        return len(waiting)

    def _why_ask(self, outbound: Outbound, host: str) -> str:
        label = LABELS.get(outbound.kind, outbound.kind)
        reaches = outbound.kind in ("email.send", "message.send") or outbound.kind.startswith("web.")
        who = outbound.person or host or ("this address" if "@" in outbound.target else "this number")
        if outbound.kind in self.policy.ask:
            return f"you asked me to check before {label} (gate.ask)"
        for rule in self.rules.all() if self.rules is not None else ():
            if rule.applies(outbound, host) and (rule.kind != "*" or outbound.kind not in READING):
                return f"you asked me to check {rule.describe()}"
        if outbound.kind in READING:
            return ""
        if outbound.unvetted:
            return f"it's another program's tool ({outbound.target}), and I can't tell what it will do"
        if reaches and not outbound.known:
            return f"{who} isn't in your contacts"
        with self._lock:
            first = reaches and _key(outbound) not in self._read()["seen"]
        if first:
            return f"I haven't done that with {who} before"
        here = current()
        if here.origin == "plan":
            return "it's a step of my own plan, not something you asked for in those words"
        if outbound.untrusted:
            return "the address or the words came from a web page, an email, or a message"
        if here.confidence is not None and here.confidence < float(getattr(self.policy, "confidence", 0.7)):
            return "I'm not sure I understood you"
        return ""

    def _count(self, kind: str) -> int:
        with self._lock:
            return int(self._read()["counts"].get(kind, 0))

    def _read(self) -> dict[str, Any]:
        data = read_json(self.ledger, {})
        cutoff = (datetime.now().astimezone() - timedelta(days=DONE_DAYS)).isoformat(timespec="seconds")
        return {"counts": dict(data.get("counts", {})) if data.get("day") == self._today().isoformat() else {},
                "seen": list(data.get("seen", [])),
                "done": {key: when for key, when in dict(data.get("done", {})).items() if when >= cutoff}}


@dataclass
class Pending:
    number: int
    outbound: Outbound
    created: datetime
    why: str = ""
    decided: threading.Event = field(default_factory=threading.Event)
    answer: bool | None = None


class Approvals:
    """Approvals for work running in the background, which can't wait for a spoken yes in the conversation."""

    def __init__(self, announce: Callable[..., None] | None = None, timeout: float = 900) -> None:
        self.announce, self.timeout = announce, timeout
        self._pending: dict[int, Pending] = {}
        self._number = 0
        self._lock = threading.Lock()

    def ask(self, outbound: Outbound, timeout: float | None = None, why: str = "") -> bool | None:
        """True or False as the owner answered; ``None`` when no answer came in time."""
        with self._lock:
            self._number += 1
            pending = Pending(self._number, outbound, datetime.now().astimezone(), why)
            self._pending[pending.number] = pending
        if self.announce is not None:
            because = f" ({why})" if why else ""
            number = pending.number
            self.announce(f"I need your approval: {outbound.summary}{because}. Say \"approve\" or \"decline\".",
                          f"**Approval {number}:** {outbound.summary}{because}", kind="approval", target=str(number),
                          brief=f"I need your approval: {outbound.summary}. Say approve or decline.",
                          settled=lambda: not self.is_waiting(number))
        try:
            if not pending.decided.wait(self.timeout if timeout is None else timeout):
                return None
            return pending.answer
        finally:
            with self._lock:
                self._pending.pop(pending.number, None)

    def waiting(self) -> list[Pending]:
        with self._lock:
            return sorted(self._pending.values(), key=lambda p: p.number)

    def is_waiting(self, number: int) -> bool:
        """Whether approval ``number`` still waits here: False once answered, or handed to the task queue."""
        with self._lock:
            return number in self._pending

    def decide(self, yes: bool, number: int | None = None) -> Reply:
        """Answer one approval, once: it leaves the queue at that moment, so a second "approve" can't land on it."""
        with self._lock:
            waiting = sorted(self._pending.values(), key=lambda p: p.number)
            if not waiting:
                return Reply("Nothing is waiting for your approval.")
            chosen = next((p for p in waiting if p.number == number), None) if number else waiting[-1]
            if chosen is None:
                return Reply(f"There's no approval {number}; say \"what's waiting\" to hear them.")
            del self._pending[chosen.number]
            chosen.answer = yes
        chosen.decided.set()
        return Reply(f"{'Approved' if yes else 'Declined'}: {chosen.outbound.summary}.")

    def describe(self) -> Reply:
        waiting = self.waiting()
        if not waiting:
            return Reply("Nothing is waiting for your approval.")
        lines = "\n".join(f"- **{p.number}.** {p.outbound.summary}" for p in waiting)
        return Reply(f"{len(waiting)} thing{'s' if len(waiting) != 1 else ''} waiting for your approval.", lines)


def through(gate: Gatekeeper | None, outbound: Outbound, question: str, run: Callable[[], Reply]) -> Result:
    """The one way an action goes out (see the module): denied gives the reason; asking becomes a spoken
    confirmation in the conversation, or an approval in the background; approved on its own, it runs at once, or,
    for a message, after the wait. Today's count goes up only when ``run`` succeeds."""
    here = current()
    fingerprint = _fingerprint(outbound, here.task) if here.task else ""

    def act() -> Reply:
        if gate is not None and fingerprint and gate.already(fingerprint):
            return Reply(f"Already done: {outbound.summary}. I won't do it twice.")
        try:
            reply = run()
        except OutboundFailed as exc:
            return Reply(str(exc))
        if gate is not None:
            gate.done(outbound, fingerprint)
        return reply

    if gate is None:
        return Confirm(question, run=act)
    verdict = gate.check(outbound)
    if not verdict.allowed:
        return Reply(verdict.reason)
    if verdict.ask:
        if not verdict.reason.endswith("(gate.ask)"):
            question = f"{question.rstrip(' .?')}? I'm asking because {verdict.reason}"
        if here.origin == "plan" and gate.approvals is not None and not here.approved:
            answer = gate.approvals.ask(outbound, why=verdict.reason)
            if answer is None:
                return Confirm(question, run=act)
            if not answer:
                raise Declined(f"You declined: {outbound.summary}.")
            return act()
        return Confirm(question, run=act)
    if outbound.kind == "message.send":
        return gate.hold(outbound, act)
    reply = act()
    if here.origin == "plan" and gate.announce is not None:
        gate.announce(f"I did that on my own: {outbound.summary}.", reply.say)
    return reply


def _host(outbound: Outbound) -> str:
    if not outbound.kind.startswith("web."):
        return ""
    return (urlsplit(outbound.target).hostname or outbound.target).lower()


def _key(outbound: Outbound) -> str:
    """Who an action reached, as a hash: an address or number for messages, a host for the web."""
    target = _host(outbound) or outbound.target.strip().casefold()
    if outbound.kind == "message.send" and sum(c.isdigit() for c in target) >= 7:
        target = re.sub(r"\D", "", target)[-10:]
    return hashlib.sha256(f"{outbound.kind.split('.')[0]}|{target}".encode()).hexdigest()[:20]


def _fingerprint(outbound: Outbound, task: str) -> str:
    return hashlib.sha256(f"{task}|{outbound.kind}|{outbound.target}|{outbound.summary}".encode()).hexdigest()[:24]


def _target(target: str) -> str:
    """What the log may say about a target: a host, or the domain of an address, never the whole address."""
    if "@" in target:
        return target.rsplit("@", 1)[1].lower()
    return urlsplit(target).hostname or ("a phone number" if any(c.isdigit() for c in target) else "someone")


def _names(text: str) -> list[str]:
    return [name.strip(" ,") for name in re.split(r",|\band\b|&", text) if name.strip(" ,")]


def _up(name: str) -> str:
    return name[:1].upper() + name[1:]


def _join(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"
