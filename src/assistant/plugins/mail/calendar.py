"""The Mac's Calendar app, through AppleScript (``osascript``): every calendar it syncs (iCloud, Google, Exchange), with
no extra accounts. Dates cross the boundary as "YYYY-MM-DD HH:MM" text, never in a locale-dependent form."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime

DATES = '''
on makeDate(s)
  set d to current date
  set day of d to 1
  set year of d to (text 1 thru 4 of s) as integer
  set month of d to (text 6 thru 7 of s) as integer
  set day of d to (text 9 thru 10 of s) as integer
  set hours of d to (text 12 thru 13 of s) as integer
  set minutes of d to (text 15 thru 16 of s) as integer
  set seconds of d to 0
  return d
end makeDate
on pad(n)
  return text -2 thru -1 of ("0" & n)
end pad
on stamp(d)
  return ((year of d) as text) & "-" & my pad((month of d) as integer) & "-" & my pad(day of d) & " " & ¬
    my pad(hours of d) & ":" & my pad(minutes of d)
end stamp
'''
LIST = '''on run argv
  set startDate to my makeDate(item 1 of argv)
  set endDate to my makeDate(item 2 of argv)
  set out to ""
  tell application "Calendar"
    repeat with c in calendars
      repeat with e in (every event of c whose start date >= startDate and start date < endDate)
        set out to out & (summary of e) & tab & my stamp(start date of e) & tab & my stamp(end date of e) & ¬
          tab & (name of c) & linefeed
      end repeat
    end repeat
  end tell
  return out
end run
''' + DATES
ADD = '''on run argv
  set startDate to my makeDate(item 2 of argv)
  set endDate to my makeDate(item 3 of argv)
  tell application "Calendar"
    if (item 4 of argv) is "" then
      set theCalendar to first calendar whose writable is true
    else
      set theCalendar to calendar (item 4 of argv)
    end if
    make new event at end of events of theCalendar with properties ¬
      {summary:(item 1 of argv), start date:startDate, end date:endDate}
  end tell
  return "ok"
end run
''' + DATES


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: datetime
    end: datetime
    calendar: str


class CalendarError(RuntimeError):
    """Calendar couldn't be reached; the message says what to allow."""


class MacCalendar:
    def __init__(self, osascript: str = "osascript", timeout: float = 60) -> None:
        self.osascript, self.timeout = osascript, timeout

    def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        found = []
        for line in self._run(LIST, _stamp(start), _stamp(end)).splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                found.append(CalendarEvent(parts[0], _parse(parts[1]), _parse(parts[2]), parts[3]))
        return sorted(found, key=lambda event: event.start)

    def add(self, title: str, start: datetime, end: datetime, calendar: str = "") -> None:
        self._run(ADD, title, _stamp(start), _stamp(end), calendar)

    def _run(self, script: str, *args: str) -> str:
        try:
            done = subprocess.run([self.osascript, "-", *args], input=script, capture_output=True, text=True,
                                  timeout=self.timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise CalendarError("The Calendar app didn't answer.") from None
        if done.returncode != 0:
            raise CalendarError("The Calendar app refused; allow Terminal (or the assistant) to control Calendar in "
                                "System Settings > Privacy & Security > Automation.")
        return done.stdout


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M")


def _parse(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
