"""twinfi's package on its distribution, with systemd: what installing, updating and removing it does.

Run by init/run.sh. $TWINFI_RT_PACKAGE is this version's package, $TWINFI_RT_OLD_PACKAGE the latest release's (none
for a distribution that had no package yet). Needs TWINFI_RT_BIN=/usr/bin/twinfi, where the packages put it.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import run, stays_false, unit_is, wait_until
from twinfi_cli.schema import HotspotJson
from twinfi_cli.services.schedule import TIMERS

setUpModule = set_up
tearDownModule = tear_down

NEW = os.environ.get("TWINFI_RT_PACKAGE", "")
OLD = os.environ.get("TWINFI_RT_OLD_PACKAGE", "")
INSTALL = {
    ".deb": ["dpkg", "-i"],
    ".rpm": ["rpm", "-U", "--force", "--nosignature"],
    ".zst": ["pacman", "-U", "--noconfirm"],
}
REMOVE = {".deb": ["dpkg", "-r"], ".rpm": ["rpm", "-e"], ".zst": ["pacman", "-R", "--noconfirm"]}
SERVICE = "twinfi.service"
UP = 90  # seconds a start by the package or the service may take
NAME = "Mia's phone"


@runtime
class PackageTest(RuntimeCase):
    settings = {"method": "hostapd"}

    def setUp(self) -> None:
        self.assertTrue(NEW, "set TWINFI_RT_PACKAGE to this version's package")
        self.assertEqual(os.environ.get("TWINFI_RT_BIN"), "/usr/bin/twinfi")
        super().setUp()

    def take_away(self) -> None:
        """As on a computer that never had it; for the next test it is there again."""
        self.addCleanup(self.install, NEW)
        self.remove()
        shutil.rmtree("/etc/twinfi", ignore_errors=True)

    @staticmethod
    def install(package: str) -> None:
        run([*INSTALL[Path(package).suffix], package], timeout=300)

    @staticmethod
    def remove() -> None:
        run([*REMOVE[Path(NEW).suffix], "twinfi"], timeout=300)

    def running(self) -> bool:
        return self.status()["active"]

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def back_online(self) -> None:
        wait_until(self.running, UP, "the hotspot after the update")
        self.phone.leave()
        self.online(self.phone, self.hotspot())

    def test_installing_it_turns_nothing_on(self) -> None:
        self.take_away()
        self.install(NEW)
        self.assertFalse(self.status()["autostart"]["enabled"], "a hotspot at every boot, which nobody asked for")
        self.assertFalse(unit_is("active", SERVICE))
        self.assertTrue(stays_false(self.running, 15), "a hotspot nobody asked for")

    def test_an_update_while_a_hotspot_runs(self) -> None:
        """It comes back by itself, as it was started, and the new version stops it whole."""
        hotspot = self.start()
        self.online(self.phone, hotspot)
        self.twinfi("clients", "name", self.phone.mac, NAME)
        self.install(NEW)
        self.back_online()
        self.assertEqual((self.hotspot()["ssid"], self.hotspot()["method"]), (hotspot["ssid"], "hostapd"))
        self.assertEqual(self.client(self.phone.mac)["name"], NAME)
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.stop_and_check()

    def test_an_update_with_the_boot_service(self) -> None:
        self.addCleanup(self.twinfi, "disable", check=False)
        self.twinfi("enable")
        wait_until(self.running, UP, "the service to start the hotspot")
        self.install(NEW)
        self.back_online()
        self.assertTrue(self.status()["autostart"]["enabled"])
        self.assertTrue(unit_is("active", SERVICE))
        self.twinfi("disable")
        self.stop_and_check()

    def test_an_update_leaves_a_stopped_hotspot_alone(self) -> None:
        self.install(NEW)
        self.assertTrue(stays_false(self.running, 10), "a hotspot nobody asked for")
        self.addCleanup(self.twinfi, "disable", check=False)
        self.twinfi("enable")
        wait_until(self.running, UP, "the service to start the hotspot")
        self.twinfi("stop")
        self.install(NEW)
        self.assertTrue(stays_false(self.running, 20), "the update undid the stop")
        self.twinfi("start")  # which the service, still the old version's, looks after
        self.back_online()
        self.twinfi("disable")
        self.stop_and_check()

    def test_an_update_from_the_latest_release(self) -> None:
        """Its settings stay. Whether the hotspot comes back is up to the release's package as well."""
        if not OLD:
            self.skipTest("the latest release has no package for this distribution")
        self.take_away()
        self.install(OLD)
        self.addCleanup(run, ["systemctl", "disable", "--now", SERVICE], check=False)
        run(["systemctl", "disable", "--now", SERVICE], check=False)  # 0.15.0's .deb turns it on
        self.twinfi("stop")
        self.configure()
        self.online(self.phone, self.start())
        self.twinfi("clients", "name", self.phone.mac, NAME)
        self.install(NEW)
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.twinfi("stop")
        self.assert_nothing_left()
        self.phone.leave()
        self.online(self.phone, self.start())  # with the same name and password
        self.assertEqual(self.client(self.phone.mac)["name"], NAME)
        self.stop_and_check()

    def test_removing_it_ends_everything_but_keeps_the_settings(self) -> None:
        self.twinfi("schedule", "00:00-23:59")  # so that its stop is not now
        self.twinfi("enable")
        wait_until(self.running, UP, "the service to start the hotspot")
        self.addCleanup(self.install, NEW)
        self.remove()
        self.assertFalse(Path("/usr/bin/twinfi").exists())
        self.assertEqual([unit for unit in (SERVICE, *TIMERS) if unit_is("active", unit)], [])
        self.assertTrue(Path("/etc/twinfi/config.json").exists(), "the settings are gone")
        self.install(NEW)
        self.assert_nothing_left()
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.online(self.phone, self.start())
        self.stop_and_check()
