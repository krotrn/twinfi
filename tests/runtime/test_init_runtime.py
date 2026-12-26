"""The boot service where systemd isn't: OpenRC on Alpine, runit on Void Linux. Run by init/run.sh."""

from __future__ import annotations

import os
import signal
from pathlib import Path
from typing import List

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import SYSTEMD, ap_interface, run, stays_false, wait_until
from twinfi_cli.schema import HotspotJson
from twinfi_cli.services.autostart import detect_init

setUpModule = set_up
tearDownModule = tear_down

UP = 90  # seconds a start by the service may take
RESTART = {"openrc": ["rc-service", "twinfi", "restart"], "runit": ["sv", "-w", "30", "restart", "twinfi"]}
PM_HOOK = Path("/etc/pm/sleep.d/10_twinfi")  # of pm-utils


def watchers() -> List[int]:
    """The service's ``twinfi run``."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            words = (entry / "cmdline").read_bytes().split(b"\0")
            supervisor = (entry / "comm").read_bytes().startswith((b"supervise", b"runsv"))
        except OSError:
            continue  # it exited meanwhile
        if b"run" in words and b"--wait-sta" in words and not supervisor:
            found.append(int(entry.name))
    return found


@runtime
class InitServiceTest(RuntimeCase):
    settings = {"method": "hostapd"}

    def setUp(self) -> None:
        self.assertFalse(SYSTEMD, "for a computer without systemd: tests/runtime/init/run.sh")
        self.init = detect_init()
        super().setUp()
        self.addCleanup(self.twinfi, "disable", check=False)

    def running(self) -> bool:
        return self.status()["active"]

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def started_again(self, before: str) -> bool:
        now = self.status()["hotspot"]
        return now is not None and now["started_at"] != before

    def enable(self) -> None:
        self.twinfi("enable")
        wait_until(self.running, UP, "the service to start the hotspot")
        self.online(self.phone, self.hotspot())

    def comes_back(self, started: str) -> None:
        wait_until(lambda: self.started_again(started), UP, "a new start")
        self.phone.leave()
        self.online(self.phone, self.hotspot())

    def test_the_service_starts_keeps_and_leaves_the_hotspot(self) -> None:
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.enable()
        autostart = self.status()["autostart"]
        self.assertEqual(autostart["init"], self.init)
        self.assertIn(autostart["enabled"], (True, None))  # not known with runit

        started = self.hotspot()["started_at"]
        run(["iw", "dev", ap_interface(self.lab), "del"])  # as drivers do
        self.comes_back(started)
        started = self.hotspot()["started_at"]
        run(RESTART[self.init])  # as a boot does
        self.comes_back(started)

        for pid in watchers():  # its supervisor starts another
            os.kill(pid, signal.SIGKILL)
        started = self.hotspot()["started_at"]
        wait_until(lambda: len(watchers()) == 1, 30, "a new watcher")
        run(["iw", "dev", ap_interface(self.lab), "del"])
        self.comes_back(started)

        started = self.hotspot()["started_at"]
        self.twinfi("disable")
        self.assertEqual(self.hotspot()["started_at"], started, "turning the service off ended the hotspot")
        self.assertEqual(watchers(), [])
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.twinfi("enable")  # at once, before runit saw that it was off
        wait_until(lambda: len(watchers()) == 1, 30, "a watcher again")
        self.twinfi("disable")
        self.assertEqual(watchers(), [])
        self.stop_and_check()

    def test_a_stop_lasts(self) -> None:
        """Both supervisors start again whatever ends: a stopped hotspot must stay so nevertheless."""
        self.enable()
        self.twinfi("stop")
        self.assertTrue(stays_false(self.running, 20), "the service undid the stop")
        self.twinfi("start")
        self.phone.leave()
        self.online(self.phone, self.hotspot())
        self.twinfi("disable")
        self.stop_and_check()

    def test_sleep(self) -> None:
        """The hook of pm-utils, where that is installed: stops it before, and brings it back after."""
        if not PM_HOOK.parent.is_dir():
            self.skipTest("no pm-utils")
        self.enable()
        self.assertTrue(PM_HOOK.exists())
        run([str(PM_HOOK), "suspend"])
        self.assertFalse(self.running())
        run([str(PM_HOOK), "resume"])
        wait_until(self.running, UP, "the hotspot after waking")
        self.assertTrue(stays_false(lambda: not self.running(), 15), "it went away again")
        self.phone.leave()
        self.online(self.phone, self.hotspot())
        self.twinfi("disable")
        self.assertFalse(PM_HOOK.exists())
        self.stop_and_check()
