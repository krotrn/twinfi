"""schedule: start and stop the hotspot at set times every day (systemd timers)."""

from __future__ import annotations

import json

from ..core import fsutil, output, paths
from ..core.errors import TwinfiError
from ..schema import ScheduleJson
from ..services import hotspot, schedule
from ..services.autostart import detect_init
from . import hotspot as hotspot_cmd
from .args import Args
from .service import twinfi_binary

START_WAIT = 30.0  # seconds a scheduled start waits for the WiFi, which may be coming up


def cmd_schedule(args: Args) -> int:
    if args.window is None:
        _show(args.json)
        return 0
    hotspot.require_root("Scheduling the hotspot")
    if args.window.strip().lower() == "apply":
        return _apply()
    if args.window.strip().lower() == "off":
        if schedule.remove():
            output.ok("Removed the schedule: the hotspot no longer starts or stops by itself.")
        else:
            output.info("There was no schedule.")
        return 0
    wanted = schedule.parse(args.window, args.days)
    if detect_init() != "systemd":
        raise TwinfiError(
            "A schedule needs systemd timers.",
            hints=["Elsewhere, run `twinfi start` and `twinfi stop` from cron at the times you want."],
        )
    schedule.install(wanted, twinfi_binary())
    output.ok(f"The hotspot starts at {wanted.on} and stops at {wanted.off}, {_days(wanted.days)}.")
    return 0


def _apply() -> int:
    """Start the hotspot inside the window, stop it outside (the timers run this)."""
    wanted = schedule.current()
    if wanted is None:
        output.info("No schedule.")
        return 0
    running = hotspot.current() is not None
    if wanted.covers(schedule.now()):
        if running:
            return 0
        output.info(f"Starting the hotspot: the schedule ({wanted}) has it on now.")
        return hotspot_cmd.cmd_start(Args(wait_sta=START_WAIT))
    # A start on its way (a resume after sleep, a watcher waiting for the WiFi) gives way too.
    fsutil.remove(paths.RESUME_MARKER)
    hotspot.request_stop()
    if not running:
        return 0
    output.info(f"Stopping the hotspot: the schedule ({wanted}) has it off now.")
    return hotspot_cmd.cmd_stop(Args())


def _days(days: str) -> str:
    return "every day" if days == "daily" else f"on {days}"


def _show(as_json: bool) -> None:
    current = schedule.current()
    if as_json:
        document: ScheduleJson = {"on": current.on, "off": current.off, "days": current.days} if current else None
        print(json.dumps(document))
        return
    if current is None:
        output.info("No schedule. Set one with: sudo twinfi schedule 08:00-23:00 [--days mon-fri]")
    else:
        output.info(f"Schedule: {current} (starts at {current.on}, stops at {current.off}, {_days(current.days)})")
