"""A daily schedule for the hotspot: systemd timers that bring it in line with a time window.

Both timers run ``twinfi schedule apply``, which starts the hotspot inside the
window and stops it outside, so a time missed while the computer was off
(``Persistent=``), or a boot in the middle of the night, ends the same way.
The timer units are the record: ``twinfi-on.timer`` carries the schedule in a
comment, so what is installed and what twinfi reports can't disagree. Only
systemd; the caller checks.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from ..core import fsutil, output, paths, shell
from ..core.errors import TwinfiError, UsageError
from ..schema import ScheduleJson

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_NAMED_DAYS = {"daily": "daily", "everyday": "daily", "weekdays": "mon-fri", "weekends": "sat,sun"}
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_HEADER = "# twinfi schedule: "
SERVICE = "twinfi-schedule.service"
TIMERS = ("twinfi-on.timer", "twinfi-off.timer")
_UNITS = (SERVICE,) + TIMERS
APPLY_WAIT_SECONDS = 120.0  # how long remove() waits for a scheduled start under way
BOOT_DELAY = "2min"  # after a boot, apply the window once the boot service had its go


def now() -> datetime:
    """Local time, naive, as the schedule's times are."""
    return datetime.now()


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
        raise UsageError(f"A schedule is ON-OFF, such as 08:00-23:00, not {window!r}.")
    schedule = Schedule(_time(on), _time(off), _days(days))
    if schedule.on == schedule.off:
        raise UsageError("The hotspot can't start and stop at the same time.")
    return schedule


def units(schedule: Schedule, binary: str) -> Dict[str, str]:
    """The unit files for ``schedule``, by name, running ``binary``."""
    start, stop = schedule.calendars()
    files = {
        SERVICE: (
            "[Unit]\nDescription=twinfi: start or stop the hotspot on schedule\nAfter=NetworkManager.service\n\n"
            # `schedule apply` tries a failed start again itself; oneshot units have no start timeout.
            f"[Service]\nType=oneshot\nExecStart={binary} schedule apply\n"
        )
    }
    for timer, verb, calendar, extra in (
        (TIMERS[0], "start", start, ""),
        (TIMERS[1], "stop", stop, f"OnBootSec={BOOT_DELAY}\n"),
    ):
        files[timer] = (
            f"{_HEADER}{schedule}\n[Unit]\nDescription=twinfi: {verb} the hotspot on schedule\n\n"
            f"[Timer]\nOnCalendar={calendar}\n{extra}Persistent=true\nAccuracySec=1s\nUnit={SERVICE}\n\n"
            "[Install]\nWantedBy=timers.target\n"
        )
    return files


def current() -> Optional[Schedule]:
    """The installed schedule; None if there is none, or it isn't twinfi's."""
    try:
        first = (paths.SYSTEMD_UNIT_DIR / TIMERS[0]).read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    if not first.startswith(_HEADER):
        return None
    window, _, days = first[len(_HEADER) :].partition(" ")
    try:
        return parse(window, days)
    except UsageError:
        return None


def info() -> ScheduleJson:
    """The installed schedule as ``--json`` output has it."""
    schedule = current()
    return {"on": schedule.on, "off": schedule.off, "days": schedule.days} if schedule else None


def install(schedule: Schedule, binary: str) -> None:
    """Install and start the timers for ``schedule``, replacing any earlier ones; if systemd
    won't take them, nothing is left behind. Root."""
    remove()
    paths.SYSTEMD_UNIT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        for name, text in units(schedule, binary).items():
            fsutil.atomic_write(paths.SYSTEMD_UNIT_DIR / name, text, mode=0o644)
        shell.run(["systemctl", "daemon-reload"]).check("Reloading systemd")
        shell.run(["systemctl", "enable", "--now", *TIMERS]).check("Starting the schedule's timers")
    except TwinfiError:
        _remove_files()
        raise
    # A timer that hasn't fired yet waits for its time: bring the hotspot in line now.
    shell.run(["systemctl", "start", "--no-block", SERVICE])


def remove() -> bool:
    """Stop and remove the timers; True if there were any. Root.

    A scheduled start or stop under way is waited for, not killed: killed halfway, a start
    would leave the hotspot half set up. The files go even if systemd won't stop the
    timers (no systemd running, say), so none is left to run a twinfi that is gone.
    """
    present = [name for name in _UNITS if (paths.SYSTEMD_UNIT_DIR / name).exists()]
    if not present:
        return False
    for timer in TIMERS:
        if timer in present:
            result = shell.run(["systemctl", "disable", "--now", timer])
            if not result.ok:
                output.warn(f"Could not stop {timer}: {result.message()}")
        fsutil.remove(paths.SYSTEMD_UNIT_DIR / timer)  # an apply waiting to retry a start sees it gone, and ends
    _wait_for_apply()
    shell.run(["systemctl", "stop", SERVICE])  # a retry it had pending; nothing runs now
    _remove_files()
    return True


def _wait_for_apply() -> None:
    deadline = time.monotonic() + APPLY_WAIT_SECONDS
    while time.monotonic() < deadline:
        state = shell.run(["systemctl", "is-active", SERVICE]).stdout.strip()
        if state not in ("activating", "active", "deactivating", "reloading"):
            return
        time.sleep(1.0)


def _remove_files() -> None:
    for name in _UNITS:
        fsutil.remove(paths.SYSTEMD_UNIT_DIR / name)
    shell.run(["systemctl", "daemon-reload"])
