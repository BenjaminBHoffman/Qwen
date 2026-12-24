"""Announcements (Q-NOTE1 to Q-NOTE4; decisions 151 to 157): what Qwen tells the owner unprompted, said aloud first,
then posted as a notification when nobody answers.

What's announced: a task finished or failed, an approval Qwen needs, a reminder that's due, news from a capability
(an interview request), and notices that can't wait (a message about to go out).

The rules, applied by ``tick`` from the clock and what has happened, so a fake clock tests every one:
- During quiet hours or the Mac's Focus, nothing is said: the open windows show the announcement silently, and it's
  posted as a notification at once (Q-NOTE4).
- While the owner is in a conversation turn, an announcement waits for the pause after it (two minutes at most),
  and is then said briefly, with the detail on screen (Q-NOTE2).
- Otherwise every open window says it (Q-NOTE1). A window that's busy says so, and says it when it's free.
- If no window has said it ten seconds after it went out (a minute when a window said it would), nobody heard it, so
  it becomes a notification then.
- Once said, Qwen waits ``listen_seconds`` (twenty) for the owner: anything they say or tap counts as an answer, but
  an approval waits for approve or decline. With no answer it becomes a notification (Q-NOTE3), with Open, Approve,
  and Decline where they apply.
- An announcement settled before then (an approval decided on another device) is dropped, said or not.
- A notice that can't wait (a message going out in ten seconds) is said at once, even mid-turn, and never becomes a
  notification: by the time one would go out, it's moot.
- Notifications that fall due together go out as one.

Guarantees: every method is safe from any thread, and ``announce`` never raises into its caller; a failing window
or notification channel is logged.

Security assumptions: announcement text is meant for the owner's eyes. Notification links only open the paired
window (over Tailscale), where a decision takes a tap: a link can never approve anything by itself.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as clock_time
from typing import Protocol
from urllib.parse import urlencode

log = logging.getLogger(__name__)

KINDS = frozenset({"done", "failed", "approval", "reminder", "info", "notice"})
HEADINGS = {"done": "finished", "failed": "something went wrong", "approval": "needs your approval",
            "reminder": "reminder"}
DELIVER_SECONDS = 10.0
PENDING_SECONDS = 60.0
HOLD_MOST = 120.0
_RANGE = re.compile(r"\s*([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-3]):([0-5]\d)\s*")
_SENTENCE = re.compile(r"(.+?[.!?])(?:\s|$)")


@dataclass(frozen=True)
class QuietHours:
    """When Qwen says nothing aloud (``announce.quiet_hours``): from ``start`` to ``end``, across midnight if so."""

    start: clock_time | None = None
    end: clock_time | None = None

    @classmethod
    def parse(cls, text: str) -> QuietHours:
        """\"22:00-07:00\", or \"\" (or \"off\") for none; anything else is a ``ValueError``."""
        if not text.strip() or text.strip().lower() == "off":
            return cls()
        found = _RANGE.fullmatch(text)
        if found is None:
            raise ValueError("announce.quiet_hours must be two 24-hour times such as \"22:00-07:00\", or \"\" for "
                             f"none, not {text!r}.")
        start, end = (clock_time(int(found[1]), int(found[2])), clock_time(int(found[3]), int(found[4])))
        if start == end:
            raise ValueError("announce.quiet_hours starts and ends at the same time; use \"\" for none.")
        return cls(start, end)

    def covers(self, moment: datetime) -> bool:
        if self.start is None or self.end is None:
            return False
        now = moment.time().replace(second=0, microsecond=0)
        if self.start < self.end:
            return self.start <= now < self.end
        return now >= self.start or now < self.end

    def describe(self) -> str:
        if self.start is None or self.end is None:
            return "none"
        return f"{_clock(self.start)} to {_clock(self.end)}"


@dataclass(frozen=True)
class Announcement:
    """Something to tell the owner. ``brief`` is said instead of ``say`` during a conversation (the first sentence of
    ``say`` when empty); ``target`` is what Approve and Decline answer ("3" for approval 3, "task 5" for task 5);
    ``settled``, when given, says the matter is over (an approval decided elsewhere), so there's nothing to tell."""

    say: str
    show: str = ""
    kind: str = "info"
    brief: str = ""
    target: str = ""
    urgent: bool = False
    settled: Callable[[], bool] | None = field(default=None, compare=False)

    def mention(self) -> str:
        if self.brief.strip():
            return self.brief.strip()
        found = _SENTENCE.match(self.say.strip())
        return found[1] if found else self.say.strip()


@dataclass(frozen=True)
class Notice:
    """A notification, as ``Notifier.send`` takes it; ``kind`` and ``target`` are one announcement's (\"\" for
    several), so the Mac app can offer Approve and Decline for an approval."""

    title: str
    message: str
    link: str = ""
    urgent: bool = False
    actions: tuple[tuple[str, str], ...] = ()
    kind: str = ""
    target: str = ""


class Feed(Protocol):
    """The open windows: shows (and, with ``speak``, says) an announcement, and returns its event's number."""

    def __call__(self, say: str, show: str, *, kind: str, speak: bool, target: str, listen: float) -> int: ...


def window_link(host: str, target: str = "", answer: str = "") -> str:
    """The paired window's address over Tailscale (``remote.hostname``), opened on an approval when one is given;
    empty without remote access, since a link to 127.0.0.1 means nothing on the phone."""
    if not host:
        return ""
    if not target:
        return f"https://{host}/"
    query = {"approval": target, **({"answer": answer} if answer else {})}
    return f"https://{host}/?{urlencode(query)}"


def notification(notes: Sequence[Announcement], *, name: str, host: str = "") -> Notice:
    """One notification for ``notes``: with its own heading, link, and buttons for one, and a list for several."""
    if len(notes) == 1:
        note = notes[0]
        heading = HEADINGS.get(note.kind, "")
        link = window_link(host, note.target if note.kind == "approval" else "")
        actions: list[tuple[str, str]] = [("Open", link)] if link else []
        if link and note.kind == "approval" and note.target:
            actions += [("Approve", window_link(host, note.target, "approve")),
                        ("Decline", window_link(host, note.target, "decline"))]
        return Notice(f"{name}: {heading}" if heading else name, note.say, link,
                      note.urgent or note.kind == "approval", tuple(actions), note.kind, note.target)
    link = window_link(host)
    lines = "\n".join(f"- {note.mention()}" for note in notes)
    return Notice(f"{name}: {len(notes)} updates", lines, link, any(note.urgent for note in notes),
                  (("Open", link),) if link else ())


@dataclass
class _Item:
    number: int
    note: Announcement
    created: float
    event: int = 0
    out: float | None = None
    pending: bool = False
    said_from: float | None = None
    answer_by: float = 0.0
    answered: bool = False


class Announcer:
    """Says announcements in the open windows, listens for an answer, and posts notifications (see the module)."""

    def __init__(
        self,
        *,
        push: Feed,
        notify: Callable[..., list[str]],
        name: str = "Qwen",
        host: str = "",
        listen_seconds: float = 20.0,
        quiet: QuietHours | None = None,
        focus: Callable[[], bool | None] | None = None,
        talking: Callable[[], bool] = lambda: False,
        conversing: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        deliver_seconds: float = DELIVER_SECONDS,
        pending_seconds: float = PENDING_SECONDS,
        hold_most: float = HOLD_MOST,
    ) -> None:
        self._push, self._notify = push, notify
        self.name, self.host, self.listen_seconds = name, host, listen_seconds
        self.quiet = quiet or QuietHours()
        self._focus, self._talking, self._conversing = focus, talking, conversing
        self._clock, self._wall = clock, wall
        self.deliver_seconds, self.pending_seconds, self.hold_most = deliver_seconds, pending_seconds, hold_most
        self._lock = threading.Lock()
        self._items: dict[int, _Item] = {}
        self._events: dict[int, int] = {}
        self._number = 0
        self._owner_at = float("-inf")

    def announce(self, note: Announcement) -> None:
        """Tell the owner ``note`` as the rules say (see the module). Never raises."""
        try:
            quiet = self.quiet_reason()
            if note.kind == "notice":
                self._show(note, note.say, note.show, speak=not quiet)
                return
            if quiet:
                self._show(note, note.say, note.show, speak=False)
                log.info("An announcement (%s) became a notification at once: %s.", note.kind, quiet)
                self._send([note])
                return
            with self._lock:
                self._number += 1
                self._items[self._number] = _Item(self._number, note, self._clock())
            self.tick()
        except Exception:
            log.exception("An announcement couldn't be delivered.")

    def quiet_reason(self) -> str:
        """Why nothing may be said now ("quiet hours", "the Mac's Focus"), or empty."""
        if self.quiet.covers(self._wall()):
            return "quiet hours"
        if self._focus is not None and _safe(self._focus, None) is True:
            return "the Mac's Focus"
        return ""

    def heard(self, event: int, state: str, seconds: float = 0.0) -> bool:
        """A window's report on an announcement: ``pending`` (busy; it'll say it when it's free), ``spoken`` (it
        finished saying it, over ``seconds``), or ``ack`` (the owner tapped Got it). False for an unknown event."""
        with self._lock:
            item = self._items.get(self._events.get(event, 0))
            if item is None or state not in ("pending", "spoken", "ack"):
                return False
            now = self._clock()
            if state == "pending":
                item.pending = True
            elif state == "spoken":
                began = now - max(0.0, min(float(seconds), 600.0))
                item.said_from = began if item.said_from is None else min(item.said_from, began)
                item.answer_by = max(item.answer_by, now + self.listen_seconds)
            else:
                item.answered = True
        self.tick()
        return True

    def owner_active(self) -> None:
        """The owner said or did something (a request, from any window or Siri): it answers what was just said."""
        with self._lock:
            self._owner_at = self._clock()

    def waiting(self) -> int:
        """How many announcements are still waiting to be said or answered."""
        with self._lock:
            return len(self._items)

    def tick(self) -> None:
        """Apply the rules: release what was held, and notify what nobody heard or answered. The owner's state is
        read before the lock, and always: an announcement added meanwhile must still see that they're talking."""
        quiet = self.quiet_reason()
        talking = bool(_safe(self._talking, False))
        conversing = bool(_safe(self._conversing, False))
        due: list[Announcement] = []
        with self._lock:
            now = self._clock()
            for number, item in list(self._items.items()):
                outcome = self._step(item, now, quiet=quiet, talking=talking, conversing=conversing)
                if outcome:
                    del self._items[number]
                    self._events.pop(item.event, None)
                    if outcome == "notify":
                        due.append(item.note)
        if due:
            self._send(due)

    def run(self, stopping: threading.Event, interval: float = 1.0) -> None:
        """Tick every ``interval`` seconds until ``stopping`` is set (the voice server's announcer thread)."""
        while not stopping.wait(interval):
            try:
                self.tick()
            except Exception:
                log.exception("The announcer's check failed; it tries again in %g seconds.", interval)

    def _step(self, item: _Item, now: float, *, quiet: str, talking: bool, conversing: bool) -> str:
        note = item.note
        if note.settled is not None and _safe(note.settled, False):
            return "drop"
        if item.out is None:
            if quiet:
                self._show(note, note.say, note.show, speak=False)
                return "notify"
            if talking and now - item.created < self.hold_most:
                return ""
            say, show = note.say, note.show
            if conversing and note.mention() != note.say.strip():
                say, show = note.mention(), "\n\n".join(part for part in (note.say, note.show) if part)
            item.event, item.out = self._show(note, say, show, speak=True), now
            self._events[item.event] = item.number
            return ""
        if item.answered:
            return "drop"
        if item.said_from is None:
            wait = self.pending_seconds if item.pending else self.deliver_seconds
            return "notify" if now - item.out >= wait else ""
        if note.kind != "approval" and self._owner_at >= item.said_from:
            return "drop"
        return "notify" if now >= item.answer_by else ""

    def _show(self, note: Announcement, say: str, show: str, *, speak: bool) -> int:
        try:
            return int(self._push(say, show, kind=note.kind, speak=speak, target=note.target,
                                  listen=self.listen_seconds if speak and note.kind != "notice" else 0.0))
        except Exception:
            log.exception("An announcement couldn't reach the windows.")
            return 0

    def _send(self, notes: Sequence[Announcement]) -> None:
        notice = notification(notes, name=self.name, host=self.host)
        try:
            problems = self._notify(notice.title, notice.message, link=notice.link, urgent=notice.urgent,
                                    actions=notice.actions, kind=notice.kind, target=notice.target)
        except Exception:
            log.exception("A notification couldn't be sent.")
            return
        for problem in problems:
            log.warning("Notification: %s", problem)


def _safe[D](call: Callable[[], D], default: D) -> D:
    try:
        return call()
    except Exception:
        log.exception("An announcement check failed.")
        return default


def _clock(moment: clock_time) -> str:
    if (moment.hour, moment.minute) == (0, 0):
        return "midnight"
    if (moment.hour, moment.minute) == (12, 0):
        return "noon"
    shown = moment.hour % 12 or 12
    return f"{shown}{f':{moment.minute:02d}' if moment.minute else ''} {'AM' if moment.hour < 12 else 'PM'}"
