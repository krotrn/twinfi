"""A daily schedule for the hotspot: systemd timers that bring it in line with a time window.

Both timers run ``twinfi schedule apply``, which starts the hotspot inside the
window and stops it outside, so a time missed while the computer was off
(``Persistent=``), or a boot in the middle of the night, ends the same way.
The timer units are the record: ``twinfi-on.timer`` carries the schedule in a
comment, so what is installed and what twinfi reports can't disagree. Only
systemd; the caller checks.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Dict, Optional

from ..config.window import Schedule, parse
from ..core import fsutil, output, paths, shell
from ..core.errors import TwinfiError, UsageError
from ..schema import ScheduleJson

_HEADER = "# twinfi schedule: "
SERVICE = "twinfi-schedule.service"
TIMERS = ("twinfi-on.timer", "twinfi-off.timer")
_UNITS = (SERVICE,) + TIMERS
APPLY_WAIT_SECONDS = 120.0  # how long remove() waits for a scheduled start under way
BOOT_DELAY = "2min"  # after a boot, apply the window once the boot service had its go


def now() -> datetime:
    """Local time, naive, as the schedule's times are."""
    return datetime.now()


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


def leave_to_nixos() -> None:
    """TwinfiError on NixOS. Asked before looking for the binary to start, which is in the Nix store there."""
    if paths.NIXOS.exists():
        raise TwinfiError(
            "NixOS takes timers from the system's configuration only.",
            hints=["Run `twinfi start` and `twinfi stop` from systemd.services there, each with its own startAt."],
        )


def install(schedule: Schedule, binary: str) -> None:
    """Install and start the timers for ``schedule``, replacing any earlier ones; if systemd
    won't take them, nothing is left behind. Root."""
    leave_to_nixos()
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
