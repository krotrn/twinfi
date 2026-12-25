"""schedule: start and stop the hotspot at set times every day (systemd timers)."""

from __future__ import annotations

import json
import time
from typing import Callable

from ..config import window
from ..core import fsutil, output, paths
from ..core.errors import TwinfiError
from ..services import hotspot, schedule
from ..services.autostart import detect_init
from ..services.lifecycle import StartRefused, StopRequested
from . import hotspot as hotspot_cmd
from .args import Args
from .service import lasting_binary

START_WAIT = 30.0  # seconds a scheduled start waits for the WiFi, which may be coming up
TRIES = 5  # a start or stop that failed (no WiFi yet, the lock busy) is tried this many times in all
RETRY_SECONDS = 60.0
RETRY_STEP = 5.0  # how often a wait to retry checks it is still wanted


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
    wanted = window.parse(args.window, args.days)
    if detect_init() != "systemd":
        raise TwinfiError(
            "A schedule needs systemd timers.",
            hints=["Elsewhere, run `twinfi start` and `twinfi stop` from cron at the times you want."],
        )
    schedule.leave_to_nixos()
    schedule.install(wanted, lasting_binary())
    output.ok(f"The hotspot starts at {wanted.on} and stops at {wanted.off}, {_days(wanted.days)}.")
    return 0


def _apply() -> int:
    """Start the hotspot inside the window, stop it outside (the timers run this)."""
    wanted = schedule.current()
    if wanted is None:
        output.info("No schedule.")
        return 0
    running = hotspot.current() is not None
    if not wanted.covers(schedule.now()):
        return _stop(wanted, running)
    if running:
        return 0
    output.info(f"Starting the hotspot: the schedule ({wanted}) has it on now.")
    code = _start(wanted)
    if not wanted.covers(schedule.now()):  # the off time came meanwhile: that timer's run joined this one
        return _stop(wanted, hotspot.current() is not None)
    return code


def _start(wanted: window.Schedule) -> int:
    fsutil.remove(paths.STOP_REQUEST)  # an earlier stop (last night's) doesn't hold this start back

    def still_wanted() -> bool:  # and not stopped meanwhile with `twinfi stop`
        return not paths.STOP_REQUEST.exists() and wanted.covers(schedule.now()) and hotspot.current() is None

    # Automatic: `twinfi stop` during a try (which can wait for the WiFi) ends it, and the tries.
    return _tries(
        wanted, "start", lambda: hotspot_cmd.cmd_start(Args(wait_sta=START_WAIT, automatic=True)), still_wanted
    )


def _stop(wanted: window.Schedule, running: bool) -> int:
    # A start on its way (a resume after sleep, a watcher waiting for the WiFi) gives way too.
    fsutil.remove(paths.RESUME_MARKER)
    hotspot.request_stop()
    if not running:
        return 0
    output.info(f"Stopping the hotspot: the schedule ({wanted}) has it off now.")

    def still_wanted() -> bool:
        return not wanted.covers(schedule.now()) and hotspot.current() is not None

    return _tries(wanted, "stop", lambda: hotspot_cmd.cmd_stop(Args()), still_wanted)


def _tries(wanted: window.Schedule, what: str, attempt: Callable[[], int], still_wanted: Callable[[], bool]) -> int:
    """``attempt`` and, if it fails (no WiFi yet, another action holds the lock), again a minute
    later, up to TRIES times while ``still_wanted`` and the schedule is still ``wanted``.
    Here rather than with systemd's Restart=, which oneshot units only take from systemd 244."""
    tries = 0
    while True:
        tries += 1
        try:
            code, failure = attempt(), f"the {what} didn't work"
        except StopRequested:
            return 0
        except StartRefused:  # another try would find the same settings
            raise
        except Exception as exc:  # noqa: BLE001 - as systemd's Restart=on-failure would, whatever failed
            if tries >= TRIES:
                raise
            code, failure = 1, exc.message if isinstance(exc, TwinfiError) else str(exc) or type(exc).__name__
        if code == 0 or tries >= TRIES:
            return code
        output.warn(f"The scheduled {what} failed ({failure}); trying again in {RETRY_SECONDS:.0f} s.")
        if not _wait_to_retry(wanted, still_wanted):
            return 0


def _wait_to_retry(wanted: window.Schedule, still_wanted: Callable[[], bool]) -> bool:
    """Wait RETRY_SECONDS; False as soon as a retry isn't wanted, or the schedule was removed
    or changed (which waits for this)."""
    waited = 0.0
    while waited < RETRY_SECONDS:
        time.sleep(RETRY_STEP)
        waited += RETRY_STEP
        if schedule.current() != wanted or not still_wanted():
            return False
    return True


def _days(days: str) -> str:
    return "every day" if days == "daily" else f"on {days}"


def _show(as_json: bool) -> None:
    if as_json:
        print(json.dumps(schedule.info()))
        return
    current = schedule.current()
    if current is None:
        output.info("No schedule. Set one with: sudo twinfi schedule 08:00-23:00 [--days mon-fri]")
    else:
        output.info(f"Schedule: {current} (starts at {current.on}, stops at {current.off}, {_days(current.days)})")
