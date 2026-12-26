"""An update from the latest release to this version, by install.sh: settings, and a hotspot that runs meanwhile.

$TWINFI_RT_OLD is the release's source. Needs TWINFI_RT_BIN=/usr/local/bin/twinfi, where install.sh puts it.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import SSID, ap_interface, run, wait_until
from twinfi_cli.schema import HotspotJson

setUpModule = set_up
tearDownModule = tear_down

NEW = Path(__file__).resolve().parents[2]
OLD = os.environ.get("TWINFI_RT_OLD", "")
UP = 90  # seconds a start by a service may take
NAME = "Mia's phone"


@runtime
class UpgradeTest(RuntimeCase):
    settings = {"method": "hostapd"}

    def setUp(self) -> None:
        self.assertTrue(OLD, "set TWINFI_RT_OLD to the latest release's source")
        self.assertEqual(os.environ.get("TWINFI_RT_BIN"), "/usr/local/bin/twinfi")
        self.addCleanup(self.install, NEW)
        new = self.version(NEW)
        self.assertNotEqual(self.version(Path(OLD)), "")
        super().setUp()
        self.install(Path(OLD))
        self.configure()  # by the old one, from nothing
        print(f"\n{self.id()}: from {self.version(Path(OLD))} to {new}")

    @staticmethod
    def version(source: Path) -> str:
        """Of its latest commit's sources: two that aren't released yet have the same one."""
        text = (source / "twinfi_cli" / "__init__.py").read_text(encoding="utf-8")
        return text.partition("__version__")[2].partition('"')[2].partition('"')[0]

    def install(self, source: Path) -> None:
        """From a copy: the source may be read-only, and stays as it is."""
        with tempfile.TemporaryDirectory() as folder:
            wanted = ("install.sh", "twinfi_cli", "twinfi_gui", "panel")
            for name in wanted:
                if (source / name).is_dir():
                    shutil.copytree(source / name, Path(folder, name))
                elif (source / name).exists():
                    shutil.copy(source / name, folder)
            run(["bash", str(Path(folder, "install.sh"))], timeout=120)

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def started_again(self, before: str) -> bool:
        now = self.status()["hotspot"]
        return now is not None and now["started_at"] != before

    def test_a_hotspot_that_runs_meanwhile(self) -> None:
        """It stays up, is still looked after, and the new version stops it whole; its settings stay."""
        mine, other = self.phones
        self.twinfi("start")
        started = self.hotspot()["started_at"]
        self.online(mine, self.hotspot())
        self.online(other, self.hotspot())
        self.twinfi("clients", "name", mine.mac, NAME)
        self.twinfi("clients", "limit", mine.mac, "20000")
        self.twinfi("clients", "disconnect", other.mac, "--block")
        wait_until(lambda: not other.connected(), 15, "the other phone to be thrown out")

        self.install(NEW)
        self.assertEqual(self.hotspot()["started_at"], started, "the update ended it")
        url = self.lab.url(self.lab.server_v4)
        self.assertEqual(mine.fetch(url), self.lab.up_v4)
        self.assertEqual((self.client(mine.mac)["name"], self.client(mine.mac)["limit_kbps"]), (NAME, 20000))
        self.assertIn(other.mac, self.hotspot()["blocked"] + (self.status()["config"]["blocked_macs"] or []))
        self.twinfi("clients", "unlimit", mine.mac)
        self.assertIsNone(self.client(mine.mac)["limit_kbps"])

        # The watcher is still the old version's, whose files are gone.
        run(["iw", "dev", ap_interface(self.lab), "del"])
        wait_until(lambda: self.started_again(started), UP, "a new start")
        mine.leave()
        self.online(mine, self.hotspot())
        self.stop_and_check()

        hotspot = self.start()  # what it is set to is as before
        mine.leave()
        self.online(mine, hotspot)
        self.assertEqual(self.client(mine.mac)["name"], NAME)
        with self.assertRaises(AssertionError):
            other.wait_connected(10)
        used = self.twinfi("usage", "--json").stdout
        self.assertIn(mine.mac, used, "the history is gone")
        self.stop_and_check()

    def test_the_boot_service(self) -> None:
        """What the old version enabled runs the new one from the next start on."""
        self.addCleanup(self.twinfi, "disable", check=False)
        self.twinfi("enable")  # whose service couldn't use hostapd mode in 0.15.0: no hotspot yet
        self.install(NEW)
        self.assertTrue(self.status()["autostart"]["enabled"])
        run(["systemctl", "restart", "twinfi.service"])  # as a boot does
        wait_until(lambda: self.status()["active"], UP, "the hotspot after the service's restart")
        self.assertEqual(self.hotspot()["ssid"], SSID)
        self.online(self.phone, self.hotspot())
        self.twinfi("disable")
        self.stop_and_check()
