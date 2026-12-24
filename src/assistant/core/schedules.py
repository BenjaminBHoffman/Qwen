"""Schedules (Q-SCHED1, Q-SCHED2; decision 142): when work repeats, from how the owner says it, and starting it when
it's due.

Guarantees:
- Only what's understood is accepted: "every weekday at 8", "every Monday and Thursday at 6:30 pm", "every day at 10,
  2 pm and 6 pm", "every morning at 7", "on the 1st of every month", "tomorrow at 3 pm", "in 2 hours", "tonight", "at
  3" (the next 3 o'clock). Anything else gives ``None``, so Qwen asks instead of guessing.
- ``split_when`` finds the time in a whole sentence ("to call the bank tomorrow at 3", "tomorrow at 3 to call the
  bank") for reminders (Q-NOTE1): the run of time words that parses, and the rest is what to be reminded of.
- Times are the Mac's own wall-clock time, so 8 AM stays 8 AM across daylight saving changes.
- A due schedule queues one task. Runs missed while the Mac was off or asleep run once, at the next chance, marked
  late when more than ten minutes have passed; the other missed runs are skipped, never piled up. Nothing wakes the
  Mac.
- A one-off schedule ends after its run. A built-in schedule (the job runs, the morning brief) is made once; if the
  owner cancels it, it stays cancelled.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .taskstore import Step, TaskRecord, TaskStore
from .when import DAYS, MONTHS, parse_when

LATE = timedelta(minutes=10)
WEEKDAYS, WEEKEND = (0, 1, 2, 3, 4), (5, 6)
PARTS = {"morning": (8, 0), "afternoon": (14, 0), "evening": (18, 0), "night": (21, 0)}
_ORDINAL_WORDS = ("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth "
                  "fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth").split()
_CLOCK = r"(?:\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?|noon|midday|midnight)"
_AT = re.compile(rf"\bat ({_CLOCK}(?:\s*(?:,|and|&)\s*{_CLOCK})*)")
_ONE = re.compile(r"(?P<word>noon|midday|midnight)|(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap])?")
_IN = re.compile(r"^in (?P<amount>\d+|an?|half an?) (?P<unit>minutes?|hours?)$")
_CLOCK_WORD = re.compile(r"\d{1,2}(?::\d{2})?(?:am|pm|a\.m\.|p\.m\.)?")
_TIME_WORD = re.compile(
    r"today|tonight|tomorrow|every|each|daily|weekly|monthly|weekdays?|weekends?|days?|weeks?|months?|mornings?|"
    r"afternoons?|evenings?|nights?|noon|midday|midnight|at|on|in|this|next|of|the|a|an|half|and|minutes?|hours?|"
    r"am|pm|a\.m\.|p\.m\.|\d{1,2}(?::\d{2})?(?:am|pm|a\.m\.|p\.m\.)?|\d{1,2}(?:st|nd|rd|th)|\d{4}-\d{2}-\d{2}|"
    + "|".join([*DAYS, *(f"{day}s" for day in DAYS), *_ORDINAL_WORDS, *MONTHS]))
_OPEN_ENDED = frozenset({"and", "of", "the", "a", "an", "at", "on", "in", "this", "next", "every", "each", "half"})
_JOINS = frozenset({"to", "that", "about"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    steps TEXT NOT NULL,
    rule TEXT NOT NULL,
    said TEXT NOT NULL,
    next_run TEXT,
    last_run TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    builtin TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Rule:
    """``once`` (``on``, a local date and time), ``daily``, ``weekly`` (``days``: 0 is Monday), or ``monthly``
    (``days``: days of the month), at one or more local ``times`` (hour, minute)."""

    kind: str
    times: tuple[tuple[int, int], ...] = ((9, 0),)
    days: tuple[int, ...] = ()
    on: str = ""


def parse_rule(text: str, now: datetime) -> Rule | None:
    """The rule in what the owner said, or ``None`` when it isn't understood."""
    said = " ".join(text.casefold().replace("-", " ").replace("’", "'").split()).strip(" .!?")
    if (found := _IN.match(said)) is not None:
        amount = {"a": 1.0, "an": 1.0, "half a": 0.5, "half an": 0.5}.get(found["amount"])
        amount = float(found["amount"]) if amount is None else amount
        moment = now + (timedelta(minutes=amount) if found["unit"].startswith("minute") else timedelta(hours=amount))
        return Rule("once", ((moment.hour, moment.minute),), on=_local(moment).date().isoformat())
    part = "night" if re.search(r"\btonight\b", said) else next(
        (name for name in PARTS if re.search(rf"\b{name}s?\b", said)), "")
    times = _times(said, part)
    if times is None:
        return None
    if (days := _month_days(said)) is not None:
        return Rule("monthly", times, days)
    recurring = re.search(r"\b(?:every|each|daily|weekly|monthly)\b", said) is not None
    if re.search(r"\bweekdays?\b", said) and (recurring or "weekdays" in said):
        return Rule("weekly", times, WEEKDAYS)
    if re.search(r"\bweekends?\b", said) and (recurring or "weekends" in said):
        return Rule("weekly", times, WEEKEND)
    named = tuple(DAYS.index(day) for day in DAYS if re.search(rf"\b{day}s?\b", said))
    plural = any(re.search(rf"\b{day}s\b", said) for day in DAYS)
    if named and (recurring or plural):
        return Rule("weekly", times, tuple(sorted(set(named))))
    if re.search(r"\b(?:every|each) (?:day|morning|afternoon|evening|night)\b|\bdaily\b", said):
        return Rule("daily", times)
    if recurring:
        return None
    when = parse_when(said, _local(now))
    if when is None:
        return _next_time(times[0], now) if _AT.search(said) or part else None
    start = when[0]
    hour, minute = times[0] if _AT.search(said) or part else (start.hour, start.minute)
    return Rule("once", ((hour, minute),), on=start.date().isoformat())


def split_when(text: str, now: datetime) -> tuple[Rule, str, str] | None:
    """The time in ``text`` and the rest: ``(rule, when, what)``, or ``None`` when no time, or nothing else, is in it.

    ``parse_rule`` finds a time anywhere in what it's given, so the time is found here as a run of time words: the one
    said first and followed by "to" ("tomorrow at 3 to call the bank"), else the one at the end ("call the bank
    tomorrow at 3"), else the only one ("call the bank tomorrow to ask about the loan"). "For 3" before a time means
    "at 3". The rest, without a leading "to", "that", or "about", is what to be reminded of.
    """
    words = text.split()
    plain = [word.casefold().strip(",;:!?") for word in words]
    plain = [word if word in ("a.m.", "p.m.") else word.rstrip(".") for word in plain]
    for index, word in enumerate(plain[:-1]):
        if word == "for" and _CLOCK_WORD.fullmatch(plain[index + 1]) and (
                index + 2 >= len(plain) or not re.fullmatch(r"minutes?|hours?", plain[index + 2])):
            plain[index] = "at"
    runs: list[tuple[int, int]] = []
    start = None
    for index, word in enumerate([*plain, ""]):
        if word and _TIME_WORD.fullmatch(word):
            start = index if start is None else start
        elif start is not None:
            runs.append((start, index))
            start = None
    found = []
    for begin, end in runs:
        while end > begin and plain[end - 1] in _OPEN_ENDED:
            end -= 1
        while begin < end and plain[begin] in ("and", "of"):
            begin += 1
        rule = parse_rule(" ".join(plain[begin:end]), now) if begin < end else None
        if rule is not None and (begin, end) != (0, len(words)):
            found.append((begin, end, rule))
    if not found:
        return None
    first = next((item for item in found if item[0] == 0 and item[1] < len(words) and plain[item[1]] in _JOINS),
                 None)
    begin, end, rule = first or next((item for item in found if item[1] == len(words)), found[0])
    what = [*words[:begin], *words[end:]]
    if what and what[0].casefold() in _JOINS:
        what = what[1:]
    said = " ".join(what).strip(" ,;:")
    return (rule, " ".join(plain[begin:end]), said) if said else None


def next_after(rule: Rule, after: datetime) -> datetime | None:
    """The first run strictly after ``after`` (an aware time), in the Mac's local time; ``None`` when there's none."""
    local = _local(after).replace(tzinfo=None)
    if rule.kind == "once":
        moment = _aware(datetime.combine(date.fromisoformat(rule.on), time(*rule.times[0])))
        return moment if moment > after else None
    for offset in range(0, 400):
        day = local.date() + timedelta(days=offset)
        if rule.kind == "weekly" and day.weekday() not in rule.days:
            continue
        if rule.kind == "monthly" and day.day not in rule.days:
            continue
        for hour, minute in sorted(rule.times):
            moment = _aware(datetime.combine(day, time(hour, minute)))
            if moment > after:
                return moment
    return None


def describe(rule: Rule) -> str:
    """The rule as Qwen says it: "every weekday at 8 AM", "on the 1st of every month at 9 AM"."""
    at = "at " + _join([_clock(hour, minute) for hour, minute in sorted(rule.times)])
    if rule.kind == "once":
        return f"on {_spoken_date(date.fromisoformat(rule.on))} {at}"
    if rule.kind == "daily":
        return f"every day {at}"
    if rule.kind == "monthly":
        return f"on the {_join([_ordinal(day) for day in rule.days])} of every month {at}"
    if rule.days == WEEKDAYS:
        return f"every weekday {at}"
    if rule.days == WEEKEND:
        return f"every weekend {at}"
    return f"every {_join([DAYS[day].capitalize() for day in rule.days])} {at}"


def spoken(moment: datetime) -> str:
    """A run's time as Qwen says it: "Tuesday, December 22 at 8 AM"."""
    local = _local(moment)
    return f"{_spoken_date(local.date())} at {_clock(local.hour, local.minute)}"


@dataclass(frozen=True)
class Schedule:
    id: int
    title: str
    goal: str
    steps: tuple[Step, ...]
    rule: Rule
    said: str
    next_run: str | None
    last_run: str | None
    enabled: bool
    builtin: str


class Schedules:
    """The stored schedules (in ``data/tasks.db``, beside the tasks), and ``tick``, which queues what's due."""

    def __init__(self, path: Path, tasks: TaskStore, *,
                 clock: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> None:
        self.path = Path(path)
        self.tasks = tasks
        self._clock = clock
        self._lock = threading.RLock()
        with self._db() as db:
            db.executescript(SCHEMA)

    def add(self, title: str, rule: Rule, said: str, *, goal: str = "", steps: Sequence[Step] = (),
            builtin: str = "") -> Schedule:
        upcoming = next_after(rule, self._clock())
        with self._db() as db:
            cursor = db.execute(
                "INSERT INTO schedules (title, goal, steps, rule, said, next_run, builtin, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (title, goal, json.dumps([{"action": step.action, "slots": dict(step.slots)} for step in steps]),
                 json.dumps(asdict(rule)), said, upcoming.isoformat(timespec="seconds") if upcoming else None,
                 builtin, self._clock().isoformat(timespec="seconds")))
            schedule_id = int(cursor.lastrowid or 0)
        found = self.get(schedule_id)
        assert found is not None
        return found

    def ensure_builtin(self, key: str, title: str, rule: Rule, said: str, steps: Sequence[Step]) -> Schedule | None:
        """Make a built-in schedule the first time only; ``None`` when it's already there, or was cancelled."""
        with self._db() as db:
            if db.execute("SELECT 1 FROM schedules WHERE builtin = ?", (key,)).fetchone():
                return None
        return self.add(title, rule, said, steps=steps, builtin=key)

    def get(self, schedule_id: int) -> Schedule | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return _schedule(row) if row else None

    def schedules(self, *, everything: bool = False) -> list[Schedule]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM schedules" + ("" if everything else " WHERE enabled = 1")
                              + " ORDER BY next_run IS NULL, next_run, id").fetchall()
        return [_schedule(row) for row in rows]

    def cancel(self, schedule_id: int) -> Schedule | None:
        with self._db() as db:
            db.execute("UPDATE schedules SET enabled = 0 WHERE id = ?", (schedule_id,))
        return self.get(schedule_id)

    def resume(self, schedule_id: int) -> Schedule | None:
        found = self.get(schedule_id)
        if found is None:
            return None
        upcoming = next_after(found.rule, self._clock())
        with self._db() as db:
            db.execute("UPDATE schedules SET enabled = ?, next_run = ? WHERE id = ?",
                       (int(upcoming is not None), upcoming.isoformat(timespec="seconds") if upcoming else None,
                        schedule_id))
        return self.get(schedule_id)

    def tick(self) -> list[TaskRecord]:
        """Queue one task for each schedule that's due; returns the tasks queued."""
        now = self._clock()
        queued = []
        for schedule in self.schedules():
            if schedule.next_run is None or datetime.fromisoformat(schedule.next_run) > now:
                continue
            due = datetime.fromisoformat(schedule.next_run)
            late = due.isoformat(timespec="seconds") if now - due > LATE else ""
            queued.append(self.tasks.add(schedule.goal or schedule.title, title=schedule.title,
                                         steps=schedule.steps or None, source=f"schedule:{schedule.id}", late=late))
            upcoming = next_after(schedule.rule, now)
            with self._db() as db:
                db.execute("UPDATE schedules SET last_run = ?, next_run = ?, enabled = ? WHERE id = ?",
                           (now.isoformat(timespec="seconds"),
                            upcoming.isoformat(timespec="seconds") if upcoming else None, int(upcoming is not None),
                            schedule.id))
        return queued

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()


def _schedule(row: sqlite3.Row) -> Schedule:
    rule = json.loads(row["rule"])
    return Schedule(row["id"], row["title"], row["goal"],
                    tuple(Step(item["action"], item.get("slots") or {}) for item in json.loads(row["steps"])),
                    Rule(rule["kind"], tuple(tuple(pair) for pair in rule["times"]), tuple(rule["days"]), rule["on"]),
                    row["said"], row["next_run"], row["last_run"], bool(row["enabled"]), row["builtin"])


def _next_time(clock: tuple[int, int], now: datetime) -> Rule:
    """A time said without a day ("at 3", "this evening"): the next time the clock shows it, today or tomorrow."""
    local = _local(now)
    day = local.date() if local.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0) > local else (
        local.date() + timedelta(days=1))
    return Rule("once", (clock,), on=day.isoformat())


def _times(said: str, part: str) -> tuple[tuple[int, int], ...] | None:
    found = _AT.search(said)
    if found is None:
        return (PARTS[part],) if part else ((9, 0),)
    times = []
    for piece in re.split(r"\s*(?:,|and|&)\s*", found[1]):
        clock = _ONE.fullmatch(piece.replace(".", "").replace(" ", "").replace("am", "a").replace("pm", "p"))
        if clock is None:
            return None
        if clock["word"]:
            hour, minute = (0, 0) if clock["word"] == "midnight" else (12, 0)
        else:
            hour, minute = int(clock["hour"]), int(clock["minute"] or 0)
            if clock["half"] == "p" and hour < 12:
                hour += 12
            elif clock["half"] == "a" and hour == 12:
                hour = 0
            elif not clock["half"] and part in ("afternoon", "evening", "night") and hour < 12:
                hour += 12
            elif not clock["half"] and not part and 1 <= hour <= 7:
                hour += 12
        if hour > 23 or minute > 59:
            return None
        times.append((hour, minute))
    return tuple(dict.fromkeys(times))


def _month_days(said: str) -> tuple[int, ...] | None:
    if not re.search(r"\b(?:each|every) month\b|\bmonthly\b", said):
        return None
    words = "|".join(_ORDINAL_WORDS)
    days = [int(number) for number in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)\b", said)]
    days += [_ORDINAL_WORDS.index(word) + 1 for word in re.findall(rf"\b({words})\b", said)]
    days = sorted({day for day in days if 1 <= day <= 31})
    return tuple(days) if days else (1,)


def _local(moment: datetime) -> datetime:
    return moment.astimezone() if moment.tzinfo else moment


def _aware(naive_local: datetime) -> datetime:
    return naive_local.astimezone()


def _clock(hour: int, minute: int) -> str:
    if (hour, minute) == (12, 0):
        return "noon"
    if (hour, minute) == (0, 0):
        return "midnight"
    shown = hour % 12 or 12
    return f"{shown}{f':{minute:02d}' if minute else ''} {'AM' if hour < 12 else 'PM'}"


def _spoken_date(day: date) -> str:
    return f"{DAYS[day.weekday()].capitalize()}, {day.strftime('%B')} {day.day}"


def _ordinal(day: int) -> str:
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _join(items: Sequence[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"
