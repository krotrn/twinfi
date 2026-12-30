"""End-to-end: config, detect and status output, and old flags, through the real CLI."""

import json
import os
import subprocess
import sys
import unittest
import unittest.mock as mock
from datetime import datetime
from pathlib import Path

from tests.integration.base import PHONE, FakeWorldTestCase
from tests.support import schema_errors
from twinfi_cli import state as state_store
from twinfi_cli.config import window
from twinfi_cli.core import paths
from twinfi_cli.core.errors import TwinfiError
from twinfi_cli.schema import Status
from twinfi_cli.services import hotspot, schedule


class ConfigCommandTests(FakeWorldTestCase):
    def test_set_show_and_password_stdin(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "ssid=Cafe", "--set", "band=a")[0], 0)
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="correct horse\n")[0], 0)
        code, out, _ = self.twinfi("config", "--show-password")
        self.assertIn("correct horse", out)
        self.assertIn("Cafe", self.twinfi("config")[1])
        data = self.config_json()
        self.assertEqual(data["settings"]["band"], "a")
        self.assertNotIn("password", data)
        self.assertEqual(self.config_json("--show-password")["password"], "correct horse")
        self.assertNotIn("correct horse", self.twinfi("config")[1])

    def test_validation_errors(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "password=short")[0], 2)
        self.assertEqual(self.twinfi("config", "--set", "nonsense=1")[0], 2)
        self.assertEqual(self.twinfi("config", "--set", "noequals")[0], 2)
        _, _, err = self.twinfi("config", "--set", "password=longenough1")
        self.assertIn("shell history", err)

    def test_generate_password(self) -> None:
        code, out, _ = self.twinfi("config", "--generate-password")
        self.assertEqual(code, 0)
        self.assertIn("New password:", out)

    def test_start_with_overrides(self) -> None:
        code, _, err = self.twinfi("start", "--ssid", "FromGui", "--password-stdin", stdin="guipassword\n")
        self.assertEqual(code, 0, err)
        self.assertIn("ssid2=" + b"FromGui".hex(), self.world["hostapd_conf"])
        self.assertIn("wpa_passphrase=guipassword", self.world["hostapd_conf"])
        self.assertIn("Restart the hotspot", self.twinfi("config", "--set", "band=bg")[1])
        # Saving a setting with the value it already has (as the app's Save does) changes nothing.
        self.assertNotIn("Restart the hotspot", self.twinfi("config", "--set", "ssid=FromGui", "--set", "band=bg")[1])
        self.twinfi("stop")

    def test_profiles(self) -> None:
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        self.assertIn("* travel", self.twinfi("profile", "list")[1].replace("  ", " "))
        self.assertIn("travel", self.twinfi("profile", "show")[1])
        self.assertEqual(self.twinfi("profile", "delete", "travel")[0], 2)
        self.assertEqual(self.twinfi("profile", "show", "nope")[0], 2)
        _, _, err = self.twinfi("status", "--use-profile", "default")
        self.assertIn("deprecated", err)
        self.assertEqual(self.twinfi("profile", "delete", "travel")[0], 0)


class DetectTests(FakeWorldTestCase):
    def test_detect_json_and_text(self) -> None:
        data = self.detect_json()
        self.assertEqual(data["verdict"]["mode"], "ap+sta")
        self.assertTrue(data["capability"]["same_channel_required"])
        self.assertEqual(data["methods"]["hostapd"], "ready")
        self.assertIn("allows only one", data["methods"]["nmcli"])
        self.assertIn("wpa_supplicant", data["methods"]["p2p"])  # no control socket in this world
        status = self.status_json()
        self.assertEqual(set(data["interfaces"][0]), set(status["interfaces"][0]))  # same shape everywhere
        self.assertEqual(data["interfaces"][0]["type"], "managed")
        code, out, _ = self.twinfi("detect")
        self.assertIn("same channel", out)


class SubprocessSmokeTests(unittest.TestCase):
    """The installed entry point works as a separate process."""

    def test_version_and_completion(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        out = subprocess.run([sys.executable, "-m", "twinfi_cli", "--version"], capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0)
        self.assertIn("twinfi", out.stdout)
        for shell_name in ("bash", "zsh", "fish"):
            out = subprocess.run(
                [sys.executable, "-m", "twinfi_cli", "completion", shell_name], capture_output=True, text=True, env=env
            )
            self.assertEqual(out.returncode, 0)
            self.assertIn("clients", out.stdout)

    def test_status_check_without_hotspot(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("running as root")
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "TWINFI_PATH": "/nonexistent"}
        out = subprocess.run([sys.executable, "-m", "twinfi_cli", "status", "--check"], capture_output=True, env=env)
        self.assertEqual(out.returncode, 3)


class StatusOutputTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"  # NetworkManager's hotspot needs a card with two stations

    def test_a_status_for_each_line(self) -> None:
        def broken() -> Status:
            raise OSError("too many open files")

        code, out, _err = self.twinfi("status", "--serve", stdin="\n\n")
        lines = out.splitlines()
        self.assertEqual((code, len(lines)), (0, 2))
        for line in lines:
            self.assertEqual(schema_errors(json.loads(line), Status), [])
        with mock.patch.object(hotspot, "status", side_effect=broken):
            code, out, err = self.twinfi("status", "--serve", stdin="\n\n")
        self.assertEqual((code, out), (0, "null\nnull\n"), "it ends over one that failed")
        self.assertIn("too many open files", err)

    def test_json_has_the_schedule(self) -> None:
        self.assertIsNone(self.status_json()["schedule"])
        paths.SYSTEMD_UNIT_DIR.mkdir(parents=True)
        for name, text in schedule.units(window.parse("22:00-06:00", "weekdays"), "/usr/bin/twinfi").items():
            (paths.SYSTEMD_UNIT_DIR / name).write_text(text)
        self.assertEqual(self.status_json()["schedule"], {"on": "22:00", "off": "06:00", "days": "mon-fri"})

    def test_text_output_with_devices_and_json_start(self) -> None:
        code, out, err = self.twinfi("start", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["method"], "hostapd")
        self.update_world(stations=[{"mac": PHONE, "tx_bytes": 1_500_000, "rx_bytes": 200_000}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")

        _, out, _ = self.twinfi("status")
        self.assertIn("Clients connected: 1 · 1.7 MB used since the start", out)
        # A device the watcher counted that has left still counts.
        state_store.save_usage({"11:22:33:44:55:66": {"counted": 300_000, "last": 0, "seconds": None}})
        self.assertEqual(self.status_json()["data_used_bytes"], 2_000_000)
        _, out, _ = self.twinfi("status", "--clients")
        self.assertIn("phone", out)
        self.assertIn("192.168.42.50", out)
        _, out, _ = self.twinfi("clients")
        self.assertIn(PHONE, out)
        self.twinfi("stop")

    def test_naming_devices(self) -> None:
        # Off: by MAC address only.
        code, _, err = self.twinfi("clients", "name", "phone", "Mia")
        self.assertEqual(code, 2)  # a usage error
        self.assertIn("by its MAC address", err)
        code, out, err = self.twinfi("clients", "name", "--", PHONE, "-Mia's phone")
        self.assertEqual(code, 0, err)
        self.assertIn("-Mia's phone", out)
        self.assertIn(f"{PHONE}  -Mia's phone", self.twinfi("clients", "name")[1])

        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 android-3f2a *\n")
        listed = json.loads(self.twinfi("clients", "--json")[1])
        self.assertEqual((listed[0]["name"], listed[0]["hostname"]), ("-Mia's phone", "android-3f2a"))
        self.assertIn("-Mia's phone", self.twinfi("clients")[1])
        self.assertEqual(self.status_json()["config"]["device_names"], {PHONE: "-Mia's phone"})
        # Running: by IP or by name too, and the name works wherever a device is named.
        self.assertEqual(self.twinfi("clients", "name", "192.168.42.50", "Mia")[0], 0)
        code, _, err = self.twinfi("clients", "limit", "mia", "800")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status_json()["clients"][0]["limit_kbps"], 800)
        self.assertEqual(self.twinfi("clients", "name", "Mia")[0], 0)  # no name: forget it
        self.assertEqual(self.status_json()["config"]["device_names"], {})
        self.twinfi("stop")

    def test_device_caps(self) -> None:
        code, out, err = self.twinfi("clients", "cap", PHONE, "500MB")
        self.assertEqual(code, 0, err)
        self.assertIn("500 MB", out)
        self.assertEqual(self.status_json()["config"]["client_caps"], {PHONE: 500})
        self.assertEqual(self.twinfi("clients", "cap", PHONE, "off")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_caps"], {PHONE: 0})  # no cap for it
        code, out, _ = self.twinfi("clients", "uncap", PHONE)
        self.assertIn("data_cap", out)  # back to the profile's
        self.assertIsNone(self.status_json()["config"]["client_caps"])
        self.assertIn("had no cap of its own", self.twinfi("clients", "uncap", PHONE)[1])
        code, _, err = self.twinfi("clients", "cap", PHONE, "lots")
        self.assertEqual(code, 2, err)

        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")
        self.assertEqual(self.twinfi("clients", "cap", "phone", "1GB")[0], 0)  # running: by name too
        self.assertEqual(self.status_json()["config"]["client_caps"], {PHONE: 1000})
        self.twinfi("stop")

    def test_pausing_devices(self) -> None:
        code, out, err = self.twinfi("clients", "pause", PHONE)  # off: saved for the next start
        self.assertEqual(code, 0, err)
        self.assertIn("no internet", out)
        self.assertEqual(self.status_json()["config"]["paused_macs"], [PHONE])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")
        self.assertTrue(self.status_json()["clients"][0]["paused"])
        self.assertIn("paused", self.twinfi("clients")[1])
        self.assertIn("internet again", self.twinfi("clients", "resume", "phone")[1])
        self.assertFalse(self.status_json()["clients"][0]["paused"])
        self.assertIn("wasn't paused", self.twinfi("clients", "resume", "phone")[1])
        self.twinfi("stop")

    def test_limits_for_two_devices_and_a_changed_one(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}, {"mac": "11:22:33:44:55:66"}])
        for mac, kbps in ((PHONE, "800"), ("11:22:33:44:55:66", "900"), (PHONE, "700")):
            code, _, err = self.twinfi("clients", "limit", mac, kbps)
            self.assertEqual(code, 0, err)
        self.twinfi("stop")

    def test_a_pause_that_fails_is_not_saved(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        with mock.patch("twinfi_cli.net.clients.pause", side_effect=TwinfiError("no flower")):
            code, _, err = self.twinfi("clients", "pause", PHONE)
        self.assertEqual(code, 1)
        self.assertIn("no flower", err)
        self.assertIsNone(self.status_json()["config"]["paused_macs"])
        self.twinfi("stop")

    def test_status_says_whether_a_password_is_saved(self) -> None:
        self.assertFalse(self.status_json()["config"]["configured"])
        self.twinfi("config", "--generate-password")
        self.assertTrue(self.status_json()["config"]["configured"])
        with mock.patch("os.access", return_value=False):  # another user: one is there, whoever's
            self.assertTrue(self.status_json()["config"]["configured"])

    def test_device_screen_time(self) -> None:
        self.assertIn("No device has a screen time", self.twinfi("clients", "screentime")[1])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        code, out, err = self.twinfi("clients", "screentime", PHONE, "2h")
        self.assertEqual(code, 0, err)
        self.assertIn("2 h of internet a day", out)
        client = self.status_json()["clients"][0]
        self.assertEqual((client["paused"], client["screen_time_seconds"]), (False, 0))
        state_store.save_screen_time(datetime.now().date(), {PHONE: 7200})
        self.assertIn("2 h used today", self.twinfi("clients", "screentime")[1])
        self.twinfi("stop")
        self.twinfi("start")  # which gives no new time
        client = self.status_json()["clients"][0]
        self.assertEqual((client["paused"], client["screen_time_seconds"]), (True, 7200))
        self.assertIn("used up", self.twinfi("clients", "resume", PHONE)[1])  # why it still has none
        self.twinfi("clients", "screentime", PHONE, "3h")
        self.assertFalse(self.status_json()["clients"][0]["paused"])
        self.assertEqual(self.twinfi("clients", "screentime", PHONE, "off")[0], 0)
        self.assertIsNone(self.status_json()["clients"][0]["screen_time_seconds"])
        self.assertIn("had no screen time", self.twinfi("clients", "screentime", PHONE, "off")[1])
        self.assertEqual(self.twinfi("clients", "screentime", PHONE)[0], 2)
        self.assertEqual(self.twinfi("clients", "screentime", PHONE, "2d")[0], 2)
        self.twinfi("stop")

    def test_device_downtime(self) -> None:
        self.assertIn("No device has downtime", self.twinfi("clients", "downtime")[1])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        # Two windows that cover the whole day between them: it is in one of them now.
        now = datetime.now().strftime("%H:%M") < "12:00"
        inside, outside = ("00:00-12:00", "12:00-00:00") if now else ("12:00-00:00", "00:00-12:00")
        code, out, err = self.twinfi("clients", "downtime", PHONE, inside)
        self.assertEqual(code, 0, err)
        self.assertIn(f"no internet {inside} daily", out)
        self.assertTrue(self.status_json()["clients"][0]["paused"])
        self.assertIn(PHONE, self.twinfi("clients", "downtime")[1])
        self.assertIn("downtime", self.twinfi("clients", "resume", PHONE)[1])  # why it still has none
        self.twinfi("clients", "downtime", PHONE, outside)
        self.assertFalse(self.status_json()["clients"][0]["paused"])
        self.twinfi("config", "--set", f"client_downtime={PHONE}={inside}")
        self.assertTrue(self.status_json()["clients"][0]["paused"])
        self.assertEqual(self.twinfi("clients", "downtime", PHONE, "off")[0], 0)
        self.assertFalse(self.status_json()["clients"][0]["paused"])
        self.assertIn("had no downtime", self.twinfi("clients", "downtime", PHONE, "off")[1])
        self.assertEqual(self.twinfi("clients", "downtime", PHONE)[0], 2)
        self.twinfi("stop")

    def test_no_hotspot_is_not_a_warning(self) -> None:
        code, out, err = self.twinfi("status")
        self.assertEqual(code, 0, err)
        self.assertIn("Hotspot is not running.", out)
        self.assertNotIn("stopped unexpectedly", err)  # nothing to clean up after a normal stop

    def test_networkmanager_hotspot_has_no_subnet_line(self) -> None:
        code, _, err = self.twinfi("start", "--method", "nmcli")
        self.assertEqual(code, 0, err)
        self.addCleanup(self.twinfi, "stop")
        self.assertIsNone(self.hotspot_json()["subnet"])  # NetworkManager chooses the addresses itself
        _, out, _ = self.twinfi("status")
        self.assertIn("active on", out)
        self.assertNotIn("Subnet", out)  # not "Subnet None, gateway None"

    def test_stale_hotspot_is_reported(self) -> None:
        self.twinfi("start")
        self._kill_daemons()
        _, out, err = self.twinfi("status")
        self.assertIn("not running", out)
        self.assertIn("stopped unexpectedly", err)


class DeprecatedFlagTests(FakeWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        self.addCleanup(self.twinfi, "stop")

    def test_status_disconnect_and_limit_still_work(self) -> None:
        code, _, err = self.twinfi("status", "--limit-client", PHONE, "--limit-kbps", "300")
        self.assertEqual(code, 0, err)
        self.assertIn("deprecated", err)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 300)
        code, _, err = self.twinfi("status", "--disconnect", PHONE)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.world["stations"], [])

    def test_limit_kbps_alone_is_a_usage_error_not_a_crash(self) -> None:
        code, _, err = self.twinfi("status", "--limit-kbps", "500")
        self.assertEqual(code, 2)
        self.assertIn("must be used together", err)
