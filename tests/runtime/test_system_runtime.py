"""twinfi and the computer it runs on, with virtual radios: the boot service, the watcher, the schedule, a backup,
a report and firewalld."""

from __future__ import annotations

import json
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import PASSWORD, SSID, ap_interface, inet, json_document, run, stays_false, unit_is, wait_until
from twinfi_cli.schema import HotspotJson, PersonJson

setUpModule = set_up
tearDownModule = tear_down

UP = 90  # seconds a start by the service, the watcher or a timer may take


class SystemCase(RuntimeCase):
    settings = {"method": "hostapd"}  # for starts that aren't this test's own

    def running(self) -> bool:
        return self.status()["active"]

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def started_again(self, before: str) -> bool:
        now = self.status()["hotspot"]
        return now is not None and now["started_at"] != before


@runtime
class BootServiceTest(SystemCase):
    """twinfi enable: the service brings the hotspot up in hostapd mode, and back when something ends it."""

    def test_the_service_starts_keeps_and_stops_the_hotspot(self) -> None:
        self.addCleanup(self.twinfi, "disable", check=False)
        self.twinfi("enable")
        wait_until(self.running, UP, "the service to start the hotspot")
        self.assertEqual(self.hotspot()["method"], "hostapd", self.hotspot()["notes"])
        self.online(self.phone, self.hotspot())
        self.assertTrue(self.status()["autostart"]["enabled"])

        run(["systemctl", "restart", "twinfi.service"])  # as a boot does, with what it had saved
        wait_until(self.running, UP, "the hotspot after the service's restart")
        self.phone.leave()
        self.online(self.phone, self.hotspot())

        started = self.hotspot()["started_at"]
        run(["systemctl", "stop", "twinfi-hostapd.service"])  # one that crashes systemd starts again itself
        wait_until(lambda: self.started_again(started), UP, "a new start")
        self.phone.leave()
        self.online(self.phone, self.hotspot())

        self.twinfi("disable")
        self.assertFalse(unit_is("active", "twinfi.service"))
        self.assertFalse(self.status()["autostart"]["enabled"])
        self.stop_and_check()


@runtime
class WatcherTest(SystemCase):
    """A hotspot started by hand is watched too: a driver reset takes its interface, the watcher brings it back."""

    def test_the_hotspot_comes_back_after_its_interface_is_gone(self) -> None:
        self.online(self.phone, self.start())
        self.assertTrue(unit_is("active", "twinfi-watch.service"))
        started = self.hotspot()["started_at"]
        run(["iw", "dev", ap_interface(self.lab), "del"])
        wait_until(lambda: self.started_again(started), UP, "a new start")
        self.phone.leave()
        self.online(self.phone, self.hotspot())
        self.stop_and_check()
        self.assertFalse(unit_is("active", "twinfi-watch.service"))


@runtime
class SleepTest(SystemCase):
    """What runs before and after sleep, as systemd does it. (A virtual machine can't sleep.)"""

    HOOK = "/usr/lib/systemd/system-sleep/twinfi-sleep"

    def sleep(self) -> None:
        run([self.HOOK, "pre", "suspend"])

    def wake(self) -> None:
        run([self.HOOK, "post", "suspend"])

    def test_a_hotspot_nothing_watches(self) -> None:
        """It is stopped before, and started again after with the options it had."""
        self.configure(method="nmcli")  # which isn't there: only the option starts one
        self.twinfi("start", "--method", "hostapd")
        run(["systemctl", "stop", "twinfi-watch.service"])
        self.online(self.phone, self.hotspot())
        self.sleep()
        self.assertFalse(self.running())
        self.assert_nothing_left()
        self.wake()
        wait_until(self.running, UP, "the hotspot after waking")
        self.phone.leave()
        self.online(self.phone, self.hotspot())
        self.stop_and_check()
        self.sleep()
        self.wake()
        self.assertTrue(stays_false(self.running, 5), "waking started one that was off")

    def test_one_that_is_watched(self) -> None:
        """It is left to its watcher, which brings it back when the card comes back without it."""
        started = self.start()["started_at"]
        self.sleep()
        self.assertEqual(self.hotspot()["started_at"], started)
        run(["iw", "dev", ap_interface(self.lab), "del"])  # as drivers do
        self.wake()
        wait_until(lambda: self.started_again(started), UP, "a new start")
        self.online(self.phone, self.hotspot())
        self.stop_and_check()


@runtime
class ScheduleTest(SystemCase):
    """twinfi schedule: within its hours the hotspot runs, outside them it doesn't, and off leaves no timer."""

    def window(self, begins: timedelta, ends: timedelta) -> str:
        now = datetime.now()
        return f"{now + begins:%H:%M}-{now + ends:%H:%M}"

    def test_the_schedule_starts_and_stops_the_hotspot(self) -> None:
        self.addCleanup(self.twinfi, "schedule", "off", check=False)
        self.twinfi("schedule", self.window(timedelta(minutes=-5), timedelta(hours=2)))
        wait_until(self.running, UP, "the schedule to start the hotspot")
        self.online(self.phone, self.hotspot())
        for timer in ("twinfi-on.timer", "twinfi-off.timer"):
            self.assertTrue(unit_is("active", timer), timer)

        self.twinfi("schedule", self.window(timedelta(hours=2), timedelta(hours=3)))
        wait_until(lambda: not self.running(), UP, "the schedule to stop it")
        self.assert_nothing_left()

        self.twinfi("schedule", "off")
        self.assertEqual(list(Path("/etc/systemd/system").glob("twinfi-o*")), [])
        self.assertFalse(unit_is("active", "twinfi-on.timer"))

    def test_a_timer_starts_it(self) -> None:
        """Not twinfi's own command, but systemd at the time that was set."""
        self.addCleanup(self.twinfi, "schedule", "off", check=False)
        begins = datetime.now() + timedelta(seconds=75)  # the next full minute is at least 15 s away
        self.twinfi("schedule", f"{begins:%H:%M}-{begins + timedelta(hours=2):%H:%M}")
        self.assertFalse(self.running(), "it started before its time")
        wait_until(self.running, 80 + UP, "the timer to start the hotspot")
        self.twinfi("schedule", "off")
        self.stop_and_check()


@runtime
class BackupTest(SystemCase):
    """twinfi backup and restore: phones join with the passwords they know, after everything was lost."""

    def test_phones_join_again_after_a_restore(self) -> None:
        own, anas = self.phones
        added = cast(PersonJson, json_document(self.twinfi("people", "add", "Ana", "--json").stdout))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        file = Path(folder.name, "backup.json")
        self.twinfi("backup", str(file))
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

        shutil.rmtree("/etc/twinfi")
        self.twinfi("restore", str(file))
        hotspot = self.start()
        self.online(own, hotspot)
        anas.join(password=added["join"]["password"])
        self.addressed(anas, hotspot)
        wait_until(lambda: self.client(anas.mac)["person"] == "Ana", 30, "her phone to be known as hers")
        self.stop_and_check()


@runtime
class ReportTest(SystemCase):
    """twinfi report, with a hotspot and a phone: useful, and without what tells who they are."""

    def test_no_names_passwords_or_addresses(self) -> None:
        hotspot = self.start()
        self.online(self.phone, hotspot)
        self.twinfi("clients", "name", self.phone.mac, "Mia's phone")
        report = self.twinfi("report", "-").stdout
        base = run(["cat", f"/sys/class/net/{self.lab.ap_if}/address"]).stdout.strip()
        for private in (SSID, PASSWORD, self.phone.mac, "Mia", base):
            self.assertNotIn(private.lower(), report.lower())
        for useful in ("hostapd", "mac80211_hwsim", "nft"):
            self.assertIn(useful, report)
        self.stop_and_check()


@runtime
class FirewalldTest(SystemCase):
    """With firewalld in charge, everything goes through it, and it is as before after the stop."""

    needs = ("firewall-cmd",)

    def setUp(self) -> None:
        super().setUp()
        self.service("firewalld")
        wait_until(lambda: run(["firewall-cmd", "--state"], check=False).returncode == 0, 30, "firewalld")
        run(["firewall-cmd", "--zone=public", f"--add-interface={self.lab.up_if}"])
        self.addCleanup(run, ["firewall-cmd", "--zone=public", f"--remove-interface={self.lab.up_if}"], check=False)
        policy = run(["iptables", "-S", "FORWARD"]).stdout.split()[2]
        run(["iptables", "-P", "FORWARD", "DROP"])  # as Docker does
        self.addCleanup(run, ["iptables", "-P", "FORWARD", policy])
        self.zones = self.all_zones()

    @staticmethod
    def all_zones() -> str:
        return run(["firewall-cmd", "--list-all-zones"]).stdout

    def test_a_hotspot_with_guests_and_a_forwarded_port(self) -> None:
        hotspot = self.start()
        self.assertEqual(hotspot["firewall"].get("backend"), "firewalld")
        own, visitor = self.phones
        self.online(own, hotspot)
        port = f"http://{self.lab.up_v4}:8088/"
        own.background(sys.executable, "-m", "http.server", "--directory", "/usr/share", "80")
        self.twinfi("clients", "forward", own.mac, "8088", "80")
        wait_until(
            lambda: inet("curl", "-sf", "--max-time", "3", port, check=False).returncode == 0,
            15,
            "the port to lead to the phone",
        )
        self.twinfi("sites", "block", self.lab.inner_name)
        self.assertNotIn(self.lab.server_v4, own.lookup(self.lab.dns_v4, self.lab.inner_name))

        join = cast(PersonJson, json.loads(self.twinfi("guest", "on", "Visitors", "--json").stdout))["join"]
        visitor.join("Visitors", password=join["password"])
        lease = visitor.dhcp()
        self.assertEqual(visitor.fetch(self.lab.url(self.lab.server_v4)), self.lab.up_v4)
        self.assertFalse(visitor.ping(str(hotspot["gateway"]), count=1), "a guest reached this computer")
        self.assertFalse(own.ping(lease.ip, count=1), "the hotspot's own devices reach a guest")
        self.stop_and_check()
        self.assertEqual(self.all_zones(), self.zones, "firewalld isn't as it was")
