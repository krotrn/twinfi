"""End-to-end: the real CLI against the simulated network stack."""

import itertools
import json
import os
import stat
import subprocess
import sys
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import List, Optional, Set

from tests.integration import fakeworld
from tests.integration.base import HOME_24GHZ, FakeWorldTestCase
from tests.support import Body, BusReply, FakeBus, FakeWpaSupplicant, variant
from twinfi_cli.config import store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import strategies, wpa
from twinfi_cli.services import hotspot

PHONE = "aa:bb:cc:dd:ee:ff"


def alive(pidfile: Path) -> bool:
    try:
        os.kill(int(pidfile.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


class HostapdLifecycleTests(FakeWorldTestCase):
    def test_full_lifecycle(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("is live on", out)
        self.assertIn("Still connected to 'Home'", out)

        st = self.running()
        self.assertEqual((st.method, st.ap_interface, st.channel), ("hostapd", "wlo1_ap", 6))
        self.assertEqual(st.subnet, "192.168.42.0/24")
        world = self.world
        self.assertEqual(world["ifaces"]["wlo1_ap"]["type"], "AP")
        self.assertIn("country_code=IN", world["hostapd_conf"])
        self.assertIn("channel=6", world["hostapd_conf"])
        self.assertEqual(len(world["iptables"]), 6)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
        self.assertTrue(alive(paths.HOSTAPD_PID) and alive(paths.DNSMASQ_PID))
        nm_conf = paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf"
        self.assertIn("unmanaged-devices+=interface-name:wlo1_ap", nm_conf.read_text())
        self.assertLess(
            self.world["calls"].index(["nmcli", "general", "reload", "conf"]),
            self.world["calls"].index(["iw", "dev", "wlo1", "interface", "add", "wlo1_ap", "type", "__ap"]),
        )

        # A random password was generated and stored root-only.
        self.assertEqual(stat.S_IMODE(paths.SECRETS_PATH.stat().st_mode), 0o600)
        self.assertNotIn("changeme", paths.SECRETS_PATH.read_text())
        self.assertFalse(any("password" in " ".join(call) for call in self.world["calls"]))

        self.assertTrue(self.status_json()["active"])
        self.assertEqual(self.hotspot_json()["method"], "hostapd")
        self.assertEqual(self.twinfi("status", "--check")[0], 0)

        code, out, _ = self.twinfi("status")
        self.assertIn("active on wlo1_ap", out)

        code, out, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        world = self.world
        self.assertNotIn("wlo1_ap", world["ifaces"])
        self.assertEqual(world["iptables"], [])
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(alive(paths.HOSTAPD_PID) if paths.HOSTAPD_PID.exists() else False)
        self.assertIsNone(self.state())
        self.assertFalse(nm_conf.exists())
        self.assertEqual(self.twinfi("status", "--check")[0], 3)
        self.assertIn("No hotspot is running", self.twinfi("stop")[1])

    def test_second_start_is_refused(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 3)
        self.assertIn("already running", err)
        self.twinfi("stop")

    def test_clients(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")

        listed = self.clients_json()
        self.assertEqual(listed[0]["ip"], "192.168.42.50")

        self.assertEqual(self.twinfi("clients", "limit", "phone", "500")[0], 0)
        self.assertEqual(self.clients_json()[0]["limit_kbps"], 500)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.assertEqual(self.twinfi("clients", "unlimit", "phone")[0], 0)

        code, out, _ = self.twinfi("clients", "disconnect", "192.168.42.50", "--block")
        self.assertEqual(code, 0)
        self.assertEqual(self.world["denied"], [PHONE])
        self.assertEqual(self.running().blocked, [PHONE])
        # hostapd reads the deny file when it restarts (e.g. under systemd), so it holds the block too.
        self.assertIn(f"deny_mac_file={paths.HOSTAPD_DENY}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), f"{PHONE}\n")
        # The block is saved in the profile, so it holds after a stop and start.
        self.assertEqual(self.status_json()["config"]["blocked_macs"], [PHONE])
        self.twinfi("stop")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().blocked, [PHONE])
        self.assertIn(f"deny_mac_file={paths.HOSTAPD_DENY}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), f"{PHONE}\n")

        self.assertEqual(self.twinfi("clients", "unblock", PHONE)[0], 0)
        self.assertEqual(self.running().blocked, [])
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), "")
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        self.assertIn("No clients connected", self.twinfi("clients")[1])
        self.twinfi("stop")
        self.assertFalse(paths.HOSTAPD_DENY.exists())

    def test_blocklist_setting_applies_to_the_running_hotspot(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        code, out, _ = self.twinfi("config", "--set", f"blocked_macs={PHONE}")
        self.assertEqual(code, 0)
        self.assertIn("Applied to the running hotspot", out)
        self.assertNotIn("Restart the hotspot", out)
        self.assertEqual(self.world["denied"], [PHONE])
        self.assertEqual(self.world["stations"], [])  # blocking also disconnects it
        self.assertEqual(self.running().blocked, [PHONE])

        self.assertEqual(self.twinfi("config", "--set", "blocked_macs=")[0], 0)
        self.assertEqual(self.world["denied"], [])
        self.assertEqual(self.running().blocked, [])
        self.twinfi("stop")

    def test_speed_limits_are_saved_in_the_profile(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "500")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_limits"], {PHONE: 500})
        self.twinfi("stop")
        self.update_world(tc=[])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.assertTrue(any(PHONE in cmd for cmd in self.world["tc"]))

        # Edited in the profile: the running hotspot follows at once.
        code, out, _ = self.twinfi("config", "--set", f"client_limits={PHONE}=800")
        self.assertEqual(code, 0)
        self.assertIn("Applied to the running hotspot", out)
        self.assertNotIn("Restart the hotspot", out)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 800)
        self.assertEqual(self.twinfi("config", "--set", "client_limits=")[0], 0)
        self.assertEqual(self.running().client_limits, {})
        self.twinfi("stop")

        # While stopped, only the saved limits change, and devices are named by MAC.
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "300")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_limits"], {PHONE: 300})
        self.assertIn(f"Removed the limit for {PHONE}", self.twinfi("clients", "unlimit", PHONE)[1])
        self.assertIsNone(self.status_json()["config"]["client_limits"])
        self.assertIn("had no limit", self.twinfi("clients", "unlimit", PHONE)[1])
        self.assertEqual(self.twinfi("clients", "limit", "phone", "300")[0], 2)

    def test_editing_another_profile_leaves_the_running_hotspot_alone(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().profile, "default")
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        code, out, _ = self.twinfi("config", "--set", f"blocked_macs={PHONE}", "--set", f"client_limits={PHONE}=500")
        self.assertEqual(code, 0)
        self.assertIn("The running hotspot uses profile 'default'", out)
        self.assertEqual(self.world.get("denied", []), [])
        self.assertEqual((self.running().blocked, self.running().client_limits), ([], {}))

        # A block made on the running network is saved in that network's profile.
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE, "--block")[0], 0)
        profiles = store.load()["profiles"]
        self.assertEqual((profiles["default"]["blocked_macs"], profiles["travel"]["blocked_macs"]), ([PHONE], [PHONE]))

        self.twinfi("stop")

    def test_the_running_hotspots_profile_cant_be_deleted(self) -> None:
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.hotspot_json()["profile"], "travel")
        self.assertEqual(self.twinfi("profile", "use", "default")[0], 0)
        code, _, err = self.twinfi("profile", "delete", "travel")
        self.assertNotEqual(code, 0)
        self.assertIn("The running hotspot uses profile 'travel'", err)
        self.assertIn("travel", store.load()["profiles"])
        self.twinfi("stop")
        self.assertEqual(self.twinfi("profile", "delete", "travel")[0], 0)

    def test_a_failed_profile_save_still_records_the_limit(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        with mock.patch("twinfi_cli.services.hotspot.store.save", side_effect=OSError(28, "No space left")):
            try:
                self.twinfi("clients", "limit", PHONE, "500")
            except OSError:
                pass
        # tc holds the limit, so the state must too, or stop and unlimit couldn't remove it.
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.twinfi("stop")

    def test_share_shows_the_running_network_until_a_restart(self) -> None:
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="oldpassword\n")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="newpassword\n")[0], 0)
        self.assertEqual(self.config_json("--show-password").get("password"), "newpassword")
        join = self.join_json()
        self.assertEqual((join["password"], join["restart_needed"]), ("oldpassword", True))
        self.twinfi("stop")
        self.assertFalse(paths.JOIN_PATH.exists())
        join = self.join_json()
        self.assertEqual((join["password"], join["restart_needed"]), ("newpassword", False))

    def test_unblock_while_stopped(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", f"blocked_macs={PHONE}")[0], 0)
        code, out, _ = self.twinfi("clients", "unblock", PHONE.upper())
        self.assertEqual(code, 0)
        self.assertIn(f"Unblocked {PHONE}", out)
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        self.assertIn("wasn't blocked", self.twinfi("clients", "unblock", PHONE)[1])
        code, _, err = self.twinfi("clients", "unblock", "phone")  # hostnames need a running hotspot
        self.assertEqual(code, 2)
        self.assertIn("MAC address", err)

    def test_suspend_without_a_watcher_keeps_the_start_options(self) -> None:
        self.assertEqual(self.twinfi("start", "--method", "hostapd", "--allow-disconnect")[0], 0)
        self.assertEqual(
            self.running().start_options,
            {"method": "hostapd", "interface": None, "allow_disconnect": True, "profile": "default"},
        )
        self.assertEqual(self.twinfi("stop", "--for-resume")[0], 0)
        self.assertIsNone(self.state())
        saved = json.loads(paths.RESUME_MARKER.read_text())
        self.assertEqual(saved["method"], "hostapd")
        self.assertTrue(saved["allow_disconnect"])

        code, _, err = self.twinfi("start", "--resume")
        self.assertEqual(code, 0, err)
        self.assertFalse(paths.RESUME_MARKER.exists())
        self.assertEqual(self.running().start_options["method"], "hostapd")
        self.assertTrue(self.running().start_options["allow_disconnect"])
        self.twinfi("stop")

        # Nothing was running before sleep: the wake does nothing.
        code, out, _ = self.twinfi("start", "--resume")
        self.assertEqual(code, 0)
        self.assertIn("No hotspot to restore", out)
        self.assertIsNone(self.state())

    def test_resume_brings_back_the_same_network_after_a_profile_switch(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "ssid=Home")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        self.assertEqual(self.twinfi("config", "--set", "ssid=Travel")[0], 0)
        self.assertEqual(self.twinfi("stop", "--for-resume")[0], 0)
        code, _, err = self.twinfi("start", "--resume")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().ssid, self.running().profile), ("Home", "default"))
        self.assertIn(f"ssid2={b'Home'.hex()}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(self.status_json()["config"]["active_profile"], "travel")
        self.twinfi("stop")
        # A start of your own uses the active profile.
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().ssid, "Travel")
        self.twinfi("stop")

    def test_devices_get_the_hosts_search_domains(self) -> None:
        paths.RESOLV_CONF.parent.mkdir(parents=True, exist_ok=True)
        paths.RESOLV_CONF.write_text("nameserver 127.0.0.53\nsearch corp.example\n")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("dhcp-option=option:domain-search,corp.example", paths.DNSMASQ_CONF.read_text())
        self.twinfi("stop")

    def test_stop_holds_off_watcher_restarts_until_the_next_start(self) -> None:
        from twinfi_cli.services import hotspot

        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertTrue(paths.STOP_REQUEST.exists())
        with self.assertRaises(hotspot.StopRequested):
            hotspot.start(hotspot.StartOptions(automatic=True))
        self.assertIsNone(self.state())
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertFalse(paths.STOP_REQUEST.exists())
        self.twinfi("stop")

    def test_clients_when_not_running(self) -> None:
        self.assertIn("not running", self.twinfi("clients")[1])
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE)[0], 1)

    def test_stale_state_is_cleaned_on_start(self) -> None:
        self.twinfi("start")
        # Simulate a crash: daemons and interface vanish, state file remains.
        self._kill_daemons()
        data = self.world
        fakeworld.SYSFS = self.root / "sys" / "class" / "net"
        del data["ifaces"]["wlo1_ap"]
        (self.root / "world.json").write_text(__import__("json").dumps(data))
        for child in (paths.SYSFS_NET / "wlo1_ap").glob("*"):
            child.unlink()
        (paths.SYSFS_NET / "wlo1_ap").rmdir()

        self.assertTrue(self.status_json()["stale"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("stopped unexpectedly", err)
        self.assertEqual(len(self.world["iptables"]), 6)  # old rules removed, new ones added
        self.twinfi("stop")


class FallbackTests(FakeWorldTestCase):
    world_extra = {"hostapd_fails": True}

    def test_hostapd_failure_falls_back_to_networkmanager(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("nl80211: Could not configure driver mode", err)
        st = self.running()
        self.assertEqual(st.method, "nmcli")
        world = self.world
        self.assertEqual(world["iptables"], [])  # hostapd attempt fully rolled back
        self.assertTrue(world["nm"]["twinfi-hotspot"]["active"])
        keyfile = paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection"
        self.assertEqual(stat.S_IMODE(keyfile.stat().st_mode), 0o600)

        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertNotIn("twinfi-hotspot", self.world["nm"])
        self.assertNotIn("wlo1_ap", self.world["ifaces"])

    def test_saved_speed_limits_apply_to_a_networkmanager_hotspot(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", f"client_limits={PHONE}=500")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        st = self.running()
        self.assertEqual(st.method, "nmcli")
        self.assertEqual(st.client_limits[PHONE]["kbps"], 500)
        filters = [cmd for cmd in self.world["tc"] if "filter add" in cmd]
        self.assertTrue(filters and all(f"dev {st.ap_interface} " in cmd and PHONE in cmd for cmd in filters), filters)

        # Listing, limiting and disconnecting a device work here too; blocking doesn't.
        self.update_world(stations=[{"mac": PHONE}])
        listed = self.clients_json()
        self.assertEqual([(c["mac"], c["limit_kbps"]) for c in listed], [(PHONE, 500)])
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "800")[0], 0)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 800)
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE)[0], 0)
        self.assertEqual(self.world["stations"], [])
        code, _, err = self.twinfi("clients", "disconnect", PHONE, "--block")
        self.assertNotEqual(code, 0)
        self.assertIn("needs hostapd", err)
        # A block saved for hostapd can still be removed while this method runs.
        self.assertEqual(self.twinfi("config", "--set", f"blocked_macs={PHONE}")[0], 0)
        code, out, err = self.twinfi("clients", "unblock", PHONE)
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        self.update_world(tc=[])
        self.twinfi("stop")
        self.assertTrue(any("filter del" in cmd for cmd in self.world["tc"]), self.world["tc"])

    def test_method_option(self) -> None:
        code, _, err = self.twinfi("start", "--method", "hostapd")
        self.assertEqual(code, 1)
        self.assertIn("Could not start", err)


class WideChannelTests(FakeWorldTestCase):
    """WiFi on 5 GHz channel 149, where the whole 80 MHz block may host."""

    link = {"ssid": "Home", "freq": 5745}

    def setUp(self) -> None:
        super().setUp()
        self.twinfi("config", "--set", "width=wide")

    def test_width_20_turns_it_off(self) -> None:
        self.twinfi("config", "--set", "width=20")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertNotIn("ht_capab", self.world["hostapd_conf"])
        self.assertEqual(self.status_json()["config"]["width"], "20")
        self.twinfi("stop")

    def test_restart_after_trouble_uses_20mhz_and_says_so(self) -> None:
        state = hotspot.start(hotspot.StartOptions(basic_radio=True)).state
        self.assertNotIn("ht_capab", self.world["hostapd_conf"])
        self.assertTrue(any("connection dropped" in n for n in state.notes))
        self.assertFalse(state.fast)
        self.twinfi("stop")

    def test_80mhz_wifi6(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        conf = self.world["hostapd_conf"]
        self.assertIn("channel=149\n", conf)
        self.assertIn("he_oper_centr_freq_seg0_idx=155\n", conf)
        self.twinfi("stop")

    def test_hostapd_built_without_wifi6_still_gets_80mhz(self) -> None:
        self.update_world(hostapd_rejects=["ieee80211ax"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "hostapd")
        self.assertIn("vht_oper_chwidth=1\n", self.world["hostapd_conf"])
        self.twinfi("stop")


class SecurityTests(FakeWorldTestCase):
    def test_wpa3_is_offered_next_to_wpa2(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        conf = self.world["hostapd_conf"]
        self.assertIn("wpa_key_mgmt=WPA-PSK SAE\n", conf)
        self.assertIn("ieee80211w=1\n", conf)
        self.assertEqual(self.running().security, "wpa2/wpa3")
        self.assertIn("WPA2 and WPA3", self.twinfi("status")[1])
        self.twinfi("stop")

    def test_falls_back_to_wpa2_when_hostapd_refuses_wpa3(self) -> None:
        self.update_world(hostapd_rejects=["SAE"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "hostapd")
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", self.world["hostapd_conf"])
        self.assertNotIn("ieee80211w", self.world["hostapd_conf"])
        self.assertEqual(self.running().security, "wpa2")
        self.assertTrue(any("didn't start with WPA3" in n for n in self.running().notes))
        self.twinfi("stop")

    def test_wpa2_only_when_the_profile_says_so(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "security=wpa2")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", self.world["hostapd_conf"])
        self.assertEqual(self.running().security, "wpa2")
        self.assertEqual(self.status_json()["config"]["security"], "wpa2")
        self.twinfi("stop")


class HostapdNeverEnablesTests(FakeWorldTestCase):
    """hostapd runs but can't bring the AP up (NetworkManager held the interface on a real
    Intel card). twinfi must not report success; it should fall back to NetworkManager."""

    world_extra = {"hostapd_never_enables": True}

    def test_not_reported_live_and_falls_back(self) -> None:
        import unittest.mock as mock

        with (
            mock.patch("twinfi_cli.net.hostapd.time.sleep"),
            mock.patch("twinfi_cli.net.hostapd.time.monotonic", side_effect=itertools.count(0, 100)),
        ):
            code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("did not start broadcasting", err)
        self.assertEqual(self.running().method, "nmcli")
        self.assertEqual(self.world["iptables"], [])
        self.assertFalse((paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf").exists())
        self.twinfi("stop")

    def test_hostapd_only_fails_cleanly(self) -> None:
        import unittest.mock as mock

        with (
            mock.patch("twinfi_cli.net.hostapd.time.sleep"),
            mock.patch("twinfi_cli.net.hostapd.time.monotonic", side_effect=itertools.count(0, 100)),
        ):
            code, _, err = self.twinfi("start", "--method", "hostapd")
        self.assertEqual(code, 1)
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        self.assertIsNone(self.state())


class SingleRadioTests(FakeWorldTestCase):
    phy = "iw/no_combinations.txt"

    def test_requires_allow_disconnect(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("--allow-disconnect", err)

        code, out, err = self.twinfi("start", "--allow-disconnect")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "nmcli-single")
        self.assertIn("will drop", err)
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world["ifaces"]["wlo1"]["type"], "managed")


class DfsTests(FakeWorldTestCase):
    link = {"ssid": "Office", "freq": 5500}

    def test_dfs_channel_explained(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("DFS channel 100", err)
        self.assertIn("p2p: wpa_supplicant", err)  # no socket, and no D-Bus service either
        self.assertNotIn("wlo1_ap", self.world["ifaces"])


class WifiDirectWorld(FakeWorldTestCase):
    """A fake wpa_supplicant that creates and removes the group's interface in the fake world."""

    link = {"ssid": "NIT-Student", "freq": 5640}

    def setUp(self) -> None:
        super().setUp()
        self.refuse: Set[str] = set()
        self.ssid: Optional[str] = None
        self.wide_channel: Optional[str] = None  # what "iw dev info" says about a wide group's channel
        self.no_group = False  # accept P2P_GROUP_ADD but never create the interface
        self.wpa = FakeWpaSupplicant(paths.WPA_CTRL_DIR / "p2p-dev-wlo1", self.answer).install(self)

    def answer(self, command: str) -> Optional[str]:
        verb, _, rest = command.partition(" ")
        if verb in self.refuse:
            return "FAIL\n"
        args = rest.split()
        if verb == "SET_NETWORK" and args[1] == "ssid":
            self.ssid = bytes.fromhex(args[2]).decode()
        sysfs = paths.SYSFS_NET / "p2p-wlo1-0"
        if verb == "P2P_GROUP_ADD" and not self.no_group:
            data = self.world
            data["ifaces"]["p2p-wlo1-0"] = {"type": "P2P-GO", "addr": "e4:00:00:00:00:02", "link": None}
            data["ifaces"]["p2p-wlo1-0"]["ssid"] = self.ssid
            data["ifaces"]["p2p-wlo1-0"]["channel"] = self.wide_channel if "ht40" in args else None
            (self.root / "world.json").write_text(json.dumps(data))
            sysfs.mkdir(parents=True, exist_ok=True)
            (sysfs / "operstate").write_text("up\n")
        if verb == "P2P_GROUP_REMOVE":
            if not sysfs.exists():
                return "FAIL\n"  # as wpa_supplicant answers for a group that is already gone
            data = self.world
            data["ifaces"].pop(args[0], None)
            (self.root / "world.json").write_text(json.dumps(data))
            for child in sysfs.glob("*"):
                child.unlink()
            sysfs.rmdir()
        return self.wpa.default(command)


class WifiDirectTests(WifiDirectWorld):
    """Real case: Intel card on a campus network's DFS channel 128; the hotspot gets a channel of its own."""

    def test_hotspot_runs_on_its_own_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("p2p: hostapd and nmcli were skipped (the WiFi connection's channel can't host", out)
        self.assertIn("Channel 6 (2.4 GHz): the least crowded nearby.", out)
        self.assertIn("Your WiFi is connected on DFS channel 128", out)
        self.assertIn("they share its speed", out)
        self.assertTrue(any("p2p: hostapd and nmcli" in n for n in self.running().notes))
        st = self.running()
        self.assertEqual((st.method, st.ap_interface, st.channel, st.band), ("p2p", "p2p-wlo1-0", 6, "bg"))
        self.assertFalse(st.same_channel_required)  # the watcher must not chase the WiFi's channel
        self.assertIn("P2P_GROUP_ADD persistent=0 freq=2437", self.wpa.commands)
        self.assertIn("SET_NETWORK 0 mode 3", self.wpa.commands)
        self.assertEqual(len(self.world["iptables"]), 6)
        password = self.config_json("--show-password").get("password")
        assert password is not None
        self.assertIn(f'SET_NETWORK 0 psk "{password}"', self.wpa.commands)
        self.assertFalse(any(password in " ".join(call) for call in self.world["calls"]))  # never on a command line
        self.assertTrue(self.status_json()["active"])

        code, _, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        self.assertNotIn("p2p-wlo1-0", self.world["ifaces"])
        self.assertIn("P2P_GROUP_REMOVE p2p-wlo1-0", self.wpa.commands)
        self.assertIn("REMOVE_NETWORK 0", self.wpa.commands)
        self.assertEqual(self.wpa.networks, {})  # wpa_supplicant's own copy of the group is gone too
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_saved_speed_limits_apply_to_the_group(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        self.twinfi("config", "--set", f"client_limits={PHONE}=500")
        self.assertEqual(self.twinfi("start")[0], 0)
        st = self.running()
        self.assertEqual((st.method, st.client_limits[PHONE]["kbps"]), ("p2p", 500))

        def filters() -> List[str]:
            return [cmd for cmd in self.world["tc"] if "filter add" in cmd and PHONE in cmd]

        self.assertTrue(filters() and all("dev p2p-wlo1-0 " in cmd for cmd in filters()), filters())

        # The group (and its interface, with the filters on it) goes away under the hotspot,
        # e.g. wpa_supplicant restarted: twinfi sees the hotspot as down, and the start that
        # follows (the watcher's, or the user's) sets the limits on the new interface.
        self.answer("P2P_GROUP_REMOVE p2p-wlo1-0")
        self.update_world(tc=[])
        self.assertTrue(self.status_json()["stale"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.assertTrue(filters() and all("dev p2p-wlo1-0 " in cmd for cmd in filters()), filters())
        self.twinfi("stop")

    def test_refused_group_rolls_back_and_explains(self) -> None:
        self.refuse = {"P2P_GROUP_ADD"}
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("DFS channel 128", err)
        self.assertIn("p2p: wpa_supplicant refused to start the Wi-Fi Direct group", err)
        self.assertIn("REMOVE_NETWORK 0", self.wpa.commands)
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_intel_card_gets_80mhz_by_default(self) -> None:
        device = paths.SYSFS_NET / "wlo1" / "device"
        device.mkdir()
        (device / "driver").symlink_to("/sys/bus/pci/drivers/iwlwifi")
        self.twinfi("config", "--set", "band=a")
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertTrue(any(c.endswith(" ht40 vht he") for c in self.wpa.commands))
        self.assertTrue(self.running().fast)
        self.twinfi("stop")

    def test_reports_the_channel_wpa_supplicant_moved_it_to(self) -> None:
        # Real case: asked for 153, and a strong neighbour on 149 made it swap the two.
        self.wide_channel = "channel 149 (5745 MHz), width: 80 MHz, center1: 5775 MHz"
        self.twinfi("config", "--set", "band=a", "--set", "channel=153", "--set", "width=wide")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().channel, self.running().width), (149, 80))
        self.assertIn("channel 149, 5 GHz", out)
        self.assertIn("moved from channel 153 to 149", out)
        self.twinfi("stop")

    def test_wpa_supplicant_without_wifi6_gets_a_plain_group(self) -> None:
        self.twinfi("config", "--set", "width=wide", "--set", "band=bg")
        answer = self.answer
        self.wpa.handler = lambda c: "FAIL\n" if c.startswith("P2P_GROUP_ADD") and c.endswith(" he") else answer(c)
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "p2p")
        self.assertIn("P2P_GROUP_ADD persistent=0 freq=2437", self.wpa.commands)
        self.twinfi("stop")

    def test_group_that_never_appears_is_rolled_back(self) -> None:
        self.no_group = True
        wait = strategies._wait_for_group
        with mock.patch.object(strategies, "_wait_for_group", lambda phy, before: wait(phy, before, timeout=0)):
            code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("didn't start the Wi-Fi Direct group", err)
        self.assertEqual(self.wpa.networks, {})  # twinfi's network and wpa_supplicant's copy
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_failure_after_the_group_started_removes_it(self) -> None:
        with mock.patch.object(strategies, "share_connection", side_effect=SetupError("dnsmasq failed")):
            code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("P2P_GROUP_REMOVE p2p-wlo1-0", self.wpa.commands)
        self.assertNotIn("p2p-wlo1-0", self.world["ifaces"])
        self.assertEqual(self.wpa.networks, {})
        self.assertIsNone(self.state())

    def test_stop_after_wpa_supplicant_went_away(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.wpa.close()
        (paths.WPA_CTRL_DIR / "p2p-dev-wlo1").unlink()  # e.g. NetworkManager restarted it
        code, _, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        self.assertNotIn("p2p-wlo1-0", self.world["ifaces"])  # removed with iw instead
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_detect_says_it_works(self) -> None:
        data = self.detect_json()
        self.assertEqual(data["verdict"]["level"], "ok")
        self.assertEqual(data["methods"]["p2p"], "ready")
        self.assertTrue(data["capability"]["p2p_go_own_channel"])


class NoWifiDirectCardTests(FakeWorldTestCase):
    """A card that can't run Wi-Fi Direct on a second channel, on a DFS network: explain, touch nothing."""

    phy = "iw/intel_no_p2p_channel.txt"
    link = {"ssid": "NIT-Student", "freq": 5640}

    def test_refused_with_the_channel_explanation(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("DFS channel 128", err)
        self.assertIn("channel 36–48 or 149–165", err)
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_forcing_wifi_direct_is_refused_too(self) -> None:
        self.twinfi("config", "--set", "method=p2p")
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("p2p: the card can't run a Wi-Fi Direct group on a channel of its own", err)

    def test_detect(self) -> None:
        data = self.detect_json()
        self.assertFalse(data["capability"]["p2p_go_own_channel"])
        self.assertNotIn("p2p", data["methods"])
        self.assertEqual(data["verdict"]["level"], "warn")
        self.assertIn("channel 128, where this card can't host", data["verdict"]["warnings"][0])


class AutoBandTests(WifiDirectWorld):
    """The default band: 5 GHz when the hotspot has its own channel and the card may host there."""

    def connect(self, freq: int) -> None:
        ifaces = self.world["ifaces"]
        ifaces["wlo1"]["link"] = {"ssid": "Home", "freq": freq}
        self.update_world(ifaces=ifaces)

    def groups(self) -> List[str]:
        return [c for c in self.wpa.commands if c.startswith("P2P_GROUP_ADD")]

    def test_own_channel_is_on_5ghz(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().method, self.running().band), ("p2p", "a"))
        self.assertIn("Devices without 5 GHz can't see it", out)
        self.assertEqual(self.status_json()["config"]["band"], "auto")
        self.twinfi("stop")

    def test_24ghz_when_5ghz_fails(self) -> None:
        answer = self.wpa.handler
        self.wpa.handler = lambda c: "FAIL\n" if c.startswith("P2P_GROUP_ADD") and "freq=5" in c else answer(c)
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().channel, self.running().band), (6, "bg"))
        self.assertIn("didn't start on 5 GHz", " ".join(self.running().notes))
        self.assertNotIn("Devices without 5 GHz", out)
        self.assertEqual(len(self.world["iptables"]), 6)  # the failed attempt left nothing behind
        self.twinfi("stop")

    def test_a_chosen_band_or_channel_is_not_swapped_for_another(self) -> None:
        self.refuse = {"P2P_GROUP_ADD"}
        for setting in ("band=a", "channel=149"):
            self.wpa.commands.clear()
            self.twinfi("config", "--set", "band=auto", "--set", "channel=auto")
            self.twinfi("config", "--set", setting)
            self.assertEqual(self.twinfi("start")[0], 1)
            self.assertTrue(self.groups())
            self.assertFalse([c for c in self.groups() if "freq=2" in c], setting)

    def test_failing_on_both_bands_explains_and_cleans_up(self) -> None:
        self.refuse = {"P2P_GROUP_ADD"}
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("p2p: wpa_supplicant refused", err)
        self.assertTrue([c for c in self.groups() if "freq=2" in c])
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_sharing_the_wifis_channel_is_not_a_compromise(self) -> None:
        self.connect(2437)
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().method, self.running().channel), ("hostapd", 6))
        self.assertNotIn("Your band setting", out)
        self.twinfi("stop")

    def test_wifi_direct_stays_on_the_wifis_channel_on_either_band(self) -> None:
        self.twinfi("config", "--set", "method=p2p")
        for freq, number in ((2437, 6), (5745, 149)):
            self.connect(freq)
            code, out, err = self.twinfi("start")
            self.assertEqual(code, 0, err)
            self.assertEqual(self.running().channel, number)
            self.assertIn("so the radio doesn't have to switch", out)
            self.twinfi("stop")

    def test_hotspot_only_mode_takes_5ghz_whatever_the_wifi_used(self) -> None:
        self.connect(2437)
        self.twinfi("config", "--set", "method=nmcli-single")
        code, _, err = self.twinfi("start", "--allow-disconnect")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().band, "a")
        self.twinfi("stop")


class ChoicesTests(WifiDirectWorld):
    """The user's band, channel and method settings, and the notes that explain what was done."""

    link = HOME_24GHZ

    def test_band_that_cant_be_honoured_is_explained(self) -> None:
        self.twinfi("config", "--set", "band=a")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        st = self.running()
        self.assertEqual((st.method, st.channel, st.band), ("hostapd", 6, "bg"))
        self.assertIn("Your band setting is 5 GHz, but the hotspot is on 2.4 GHz", out)
        self.assertIn("set method to p2p", out)
        self.assertIn("Why it runs this way:", self.twinfi("status")[1])
        self.assertIn("Your band setting is 5 GHz", " ".join(self.hotspot_json()["notes"]))
        self.twinfi("stop")

    def test_wifi_direct_from_settings_uses_my_band_and_channel(self) -> None:
        self.twinfi("config", "--set", "method=p2p", "--set", "band=a", "--set", "channel=157")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        st = self.running()
        self.assertEqual((st.method, st.channel, st.band), ("p2p", 157, "a"))
        self.assertIn("P2P_GROUP_ADD persistent=0 freq=5785", self.wpa.commands)
        self.assertIn("Method p2p: chosen in your settings.", out)
        self.assertIn("Channel 157 (5 GHz): your channel setting.", out)
        self.assertIn("they share its speed", out)
        self.twinfi("stop")

    def test_wifi_direct_stays_on_the_wifis_channel_when_settings_agree(self) -> None:
        self.twinfi("config", "--set", "method=p2p")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().channel, 6)
        self.assertIn("the same as your WiFi's, so the radio doesn't have to switch", out)
        self.assertNotIn("share its speed", out)
        self.twinfi("stop")

    def test_wide_group_that_leaves_the_wifis_channel_is_refused(self) -> None:
        data = self.world
        data["ifaces"]["wlo1"]["link"] = {"ssid": "Home", "freq": 5765}
        self.update_world(ifaces=data["ifaces"])
        self.wide_channel = "channel 149 (5745 MHz), width: 80 MHz, center1: 5775 MHz"
        self.twinfi("config", "--set", "band=a", "--set", "method=p2p", "--set", "width=wide")
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().channel, self.running().fast), (153, False))
        self.twinfi("stop")

    def test_channel_setting_while_sharing_the_wifis_channel_is_explained(self) -> None:
        self.twinfi("config", "--set", "channel=11")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().channel, 6)
        self.assertIn("Your channel setting (11) is not used: the hotspot shares your WiFi's channel.", out)
        self.twinfi("stop")

    def test_blocked_channel_setting_is_explained(self) -> None:
        self.twinfi("config", "--set", "method=p2p", "--set", "band=a", "--set", "channel=44")
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().band, "a")
        self.assertNotEqual(self.running().channel, 44)
        self.assertIn("isn't allowed to start a network on channel 44", out)
        self.twinfi("stop")


@unittest.skipUnless(wpa.jeepney_installed(), "needs the jeepney D-Bus library")
class WifiDirectOverDBusTests(FakeWorldTestCase):
    """Same case on a distribution without the control socket (Fedora, openSUSE, Alpine, Void)."""

    link = {"ssid": "NIT-Student", "freq": 5640}

    def setUp(self) -> None:
        super().setUp()
        self.bus = FakeBus(self.answer).install(self)
        self.ssid: Optional[str] = None

    def answer(self, path: str, member: str, body: Body) -> BusReply:
        sysfs = paths.SYSFS_NET / "p2p-wlo1-0"
        data = self.world
        if member == "AddPersistentGroup":
            ssid = variant(body[0], "ssid")
            assert isinstance(ssid, bytes)
            self.ssid = ssid.decode()
        if member == "GroupAdd":
            data["ifaces"]["p2p-wlo1-0"] = {"type": "P2P-GO", "addr": "e4:00:00:00:00:02", "link": None}
            data["ifaces"]["p2p-wlo1-0"]["ssid"] = self.ssid
            sysfs.mkdir(parents=True, exist_ok=True)
            (sysfs / "operstate").write_text("up\n")
        if member == "Disconnect" and path == self.bus.iface_path("p2p-wlo1-0"):
            data["ifaces"].pop("p2p-wlo1-0", None)
            for child in sysfs.glob("*"):
                child.unlink()
            sysfs.rmdir()
        (self.root / "world.json").write_text(json.dumps(data))
        return self.bus.default(path, member, body)

    def test_hotspot_runs_on_its_own_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        st = self.running()
        self.assertEqual((st.method, st.p2p_backend, st.ap_interface, st.channel), ("p2p", "dbus", "p2p-wlo1-0", 6))
        self.assertEqual(st.p2p_network, "/fi/w1/wpa_supplicant1/Interfaces/0/PersistentGroups/0")
        self.assertEqual(self.bus.members(), ["GetInterface", "AddPersistentGroup", "GetInterface", "GroupAdd"])

        code, _, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        self.assertNotIn("p2p-wlo1-0", self.world["ifaces"])
        self.assertIn("Disconnect", self.bus.members())
        self.assertEqual(self.bus.groups, {})  # twinfi's group and wpa_supplicant's copy
        self.assertEqual(self.world["iptables"], [])


class NoIrChannelTests(FakeWorldTestCase):
    """Real case: Intel card, WiFi (a phone hotspot) on 5 GHz channel 44, which the card marks no-IR."""

    link = {"ssid": "Phone", "freq": 5220}

    def test_refused_up_front_with_workaround(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("5 GHz channel 44", err)
        self.assertIn("2.4 GHz", err)
        self.assertNotIn("wlo1_ap", self.world["ifaces"])  # nothing was touched
        self.assertEqual(self.world["iptables"], [])

    def test_detect_warns(self) -> None:
        data = self.detect_json()
        self.assertEqual(data["verdict"]["level"], "warn")

    def test_allow_disconnect_hosts_on_an_allowed_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        code, _, err = self.twinfi("start", "--allow-disconnect")
        self.assertEqual(code, 0, err)
        st = self.running()
        self.assertEqual(st.method, "nmcli-single")
        self.assertEqual((st.band, st.channel), ("bg", 6))  # config band, least congested allowed channel
        self.twinfi("stop")


class OfflineTests(FakeWorldTestCase):
    link = None

    def test_picks_least_congested_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().channel, 6)  # fake scan: ch1=80, ch6=30, ch11=75
        self.twinfi("stop")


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
        self.assertIn("Restart the hotspot", self.twinfi("config", "--set", "ssid=Later")[1])
        # Saving a setting with the value it already has (as the app's Save does) changes nothing.
        self.assertNotIn("Restart the hotspot", self.twinfi("config", "--set", "ssid=Later", "--set", "band=auto")[1])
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
        self.assertEqual(data["methods"]["nmcli"], "ready")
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
    def test_text_output_with_devices_and_json_start(self) -> None:
        code, out, err = self.twinfi("start", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["method"], "hostapd")
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")

        _, out, _ = self.twinfi("status")
        self.assertIn("Clients connected: 1", out)
        _, out, _ = self.twinfi("status", "--clients")
        self.assertIn("phone", out)
        self.assertIn("192.168.42.50", out)
        _, out, _ = self.twinfi("clients")
        self.assertIn(PHONE, out)
        self.twinfi("stop")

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


if __name__ == "__main__":
    unittest.main()
