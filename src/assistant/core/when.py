"""When something is, from how people say it (calendar events, and one-off schedules):
"tomorrow at 3pm", "on Friday at 10:30 for 2 hours", "December 24 at
noon". Only what's understood is accepted; anything else returns ``None``, so the assistant asks instead of guessing.

An hour without AM or PM is the afternoon from 1 to 7, and the evening whenever "tonight", "evening", or "night" is
said ("tonight at 9" is 9 PM); "tonight" without a time is 9 PM."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_TIME = re.compile(r"\bat (?:(?P<noon>noon|midday)|(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
                   r"(?P<half>a\.?m\.?|p\.?m\.?)?)\b")
_EVENING = re.compile(r"\b(?:tonight|evening|night)\b")
_LENGTH = re.compile(r"\bfor (?P<amount>\d+(?:\.\d+)?|an?|half an?) (?P<unit>minutes?|hours?)\b")


def parse_when(text: str, now: datetime) -> tuple[datetime, datetime] | None:
    said = " ".join(text.casefold().replace(",", " ").split())
    day = _day(said, now.date())
    if day is None:
        return None
    evening = _EVENING.search(said) is not None
    hour, minute = (21, 0) if re.search(r"\btonight\b", said) else (9, 0)
    if (found := _TIME.search(said)) is not None:
        if found["noon"]:
            hour = 12
        else:
            hour, minute = int(found["hour"]), int(found["minute"] or 0)
            half = (found["half"] or "").replace(".", "")
            if half == "pm" and hour < 12:
                hour += 12
            elif half == "am" and hour == 12:
                hour = 0
            elif not half and (1 <= hour <= 7 or (evening and hour < 12)):
                hour += 12
        if hour > 23 or minute > 59:
            return None
    length = timedelta(hours=1)
    if (found := _LENGTH.search(said)) is not None:
        amount = {"a": 1.0, "an": 1.0, "half a": 0.5, "half an": 0.5}.get(found["amount"])
        amount = float(found["amount"]) if amount is None else amount
        length = timedelta(minutes=amount) if found["unit"].startswith("minute") else timedelta(hours=amount)
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)
    return start, start + length


def _day(said: str, today: date) -> date | None:
    if re.search(r"\btoday\b|\btonight\b", said):
        return today
    if re.search(r"\btomorrow\b", said):
        return today + timedelta(days=1)
    if (found := re.search(rf"\b(?:next |this |on )?({'|'.join(DAYS)})\b", said)) is not None:
        return today + timedelta(days=(DAYS.index(found[1]) - today.weekday()) % 7 or 7)
    if (found := re.search(rf"\b({'|'.join(MONTHS)}) (\d{{1,2}})(?:st|nd|rd|th)?\b", said)) is not None:
        return _future(today, MONTHS.index(found[1]) + 1, int(found[2]))
    if (found := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", said)) is not None:
        try:
            return date(int(found[1]), int(found[2]), int(found[3]))
        except ValueError:
            return None
    return None


def _future(today: date, month: int, day: int) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if candidate >= today:
            return candidate
    return None
