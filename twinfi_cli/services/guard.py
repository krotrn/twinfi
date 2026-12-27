"""Watch a hotspot started with ``twinfi start``, as the service would.

On a single-channel card the hotspot holds the WiFi's channel. If the network
moves (a phone hotspot switching to 5 GHz), the WiFi can't follow while the
hotspot runs, so the laptop loses internet until someone stops the hotspot.
``start`` therefore launches ``twinfi run`` as a transient systemd unit: it
adopts the running hotspot and stops, moves or restarts it like the service.

Only on systemd, and not when twinfi.service already does the watching.
"""

from __future__ import annotations

from typing import List

from ..core import output, shell
from ..net import supervisor
from .hotspot import StartOptions

UNIT = "twinfi-watch.service"
SERVICE_UNIT = "twinfi.service"
WAIT_STA = 30
STOP_SECONDS = 95  # systemd ends it after 90


def available() -> bool:
    return supervisor.get().kind == "systemd"


def run_argv(binary: str, opts: StartOptions) -> List[str]:
    argv = [binary, "run", "--wait-sta", str(WAIT_STA)]
    if opts.method:  # otherwise the watcher reads the profile's setting, like start did
        argv += ["--method", opts.method]
    if opts.interface:
        argv += ["--interface", opts.interface]
    if opts.allow_disconnect:
        argv.append("--allow-disconnect")
    return argv


def service_watches() -> bool:
    """Is twinfi.service running, and so watching the hotspot?"""
    return available() and shell.run(["systemctl", "is-active", "--quiet", SERVICE_UNIT]).ok


def launch(binary: str, opts: StartOptions) -> bool:
    """Start the watcher for the hotspot that is up now; False if none was started."""
    if not available() or shell.run(["systemctl", "is-active", "--quiet", SERVICE_UNIT]).ok:
        return False
    # Never stop a running watcher here: it would take the new hotspot down with it.
    shell.run(["systemctl", "reset-failed", UNIT])
    result = shell.run(
        [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=twinfi watcher",
            # Line by line into the journal, not in blocks when the buffer fills.
            "--setenv=PYTHONUNBUFFERED=1",
            # If the watcher itself crashes, run it again: it adopts the running hotspot.
            # Give up after 5 crashes in 10 minutes instead of restarting forever.
            "-p",
            "Restart=on-failure",
            # A stop reaches the watcher alone, not the commands it takes the hotspot down with.
            "-p",
            "KillMode=mixed",
            "-p",
            "RestartSec=10",
            "-p",
            "StartLimitIntervalSec=600",
            "-p",
            "StartLimitBurst=5",
            "--",
            *run_argv(binary, opts),
        ]
    )
    if not result.ok:
        output.dbg("Watcher not started", stderr=result.stderr.strip())
    return result.ok


def active() -> bool:
    return available() and shell.run(["systemctl", "is-active", "--quiet", UNIT]).ok


def stop() -> bool:
    """Stop the watcher; True if one was running."""
    if not active():
        return False
    shell.run(["systemctl", "stop", UNIT], timeout=STOP_SECONDS)
    return True
