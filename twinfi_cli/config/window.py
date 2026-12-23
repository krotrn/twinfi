"""A time window that comes back every day or on some days: the hotspot's schedule, a device's downtime.

Pure: the times are local, and the caller says what time it is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from ..core.errors import UsageError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_NAMED_DAYS = {"daily": "daily", "everyday": "daily", "weekdays": "mon-fri", "weekends": "sat,sun"}
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


@dataclass(frozen=True)
class Schedule:
    on: str  # "HH:MM", local time
    off: str  # before ``on``: the next morning
    days: str  # "daily", or days and ranges: "mon-fri", "sat,sun"; the days a window begins

    def __str__(self) -> str:
        return f"{self.on}-{self.off} {self.days}"

    def weekdays(self) -> List[int]:
        """The days a window begins, as datetime.weekday() numbers."""
        if self.days == "daily":
            return list(range(7))
        found: List[int] = []
        for part in self.days.split(","):
            first, _, last = part.partition("-")
            found += range(DAYS.index(first), DAYS.index(last or first) + 1)
        return sorted(set(found))

    def overnight(self) -> bool:
        return self.off < self.on

    def covers(self, when: datetime) -> bool:
        """Is ``when`` (local) inside a window? One past midnight belongs to the day it began."""
        clock, days = when.strftime("%H:%M"), self.weekdays()
        if not self.overnight():
            return when.weekday() in days and self.on <= clock < self.off
        if clock >= self.on:
            return when.weekday() in days
        return clock < self.off and (when - timedelta(days=1)).weekday() in days

    def calendars(self) -> Tuple[str, str]:
        """systemd's OnCalendar for the start and for the stop (the next day's, overnight)."""
        starts = self.weekdays()
        stops = sorted((day + 1) % 7 for day in starts) if self.overnight() else starts
        return _calendar(starts, self.on), _calendar(stops, self.off)


def _calendar(days: List[int], at: str) -> str:
    when = f"*-*-* {at}:00"
    return when if len(days) == 7 else ",".join(DAYS[day].capitalize() for day in days) + " " + when


def _time(text: str) -> str:
    match = _TIME_RE.match(text.strip())
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise UsageError(f"A time is HH:MM, from 00:00 to 23:59, not {text!r}.")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def _day_part(part: str) -> bool:
    """Is ``part`` a day, or a range of days forward in the week ("mon-fri", not "fri-mon")?"""
    ends = part.split("-")
    if len(ends) > 2 or any(day not in DAYS for day in ends):
        return False
    return DAYS.index(ends[0]) <= DAYS.index(ends[-1])


def _days(text: Optional[str]) -> str:
    """``text`` as canonical days: "daily", "mon-fri", "mon,wed-fri"."""
    if text is None:
        return "daily"
    compact = re.sub(r"\s+", "", text.lower())
    if compact in _NAMED_DAYS:
        return _NAMED_DAYS[compact]
    parts = compact.split(",")
    if not all(_day_part(part) for part in parts):
        raise UsageError(f"Days are 'daily', 'weekdays', 'weekends' or days such as mon-fri or sat,sun, not {text!r}.")
    return ",".join(parts)


def parse(window: str, days: Optional[str]) -> Schedule:
    """``window`` "08:00-23:00" (on, then off; overnight is fine) on ``days`` (None: daily)."""
    on, sep, off = window.partition("-")
    if not sep:
        raise UsageError(f"Times are ON-OFF, such as 08:00-23:00, not {window!r}.")
    schedule = Schedule(_time(on), _time(off), _days(days))
    if schedule.on == schedule.off:
        raise UsageError("The two times can't be the same.")
    return schedule
