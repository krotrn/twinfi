"""End-to-end: the Wi-Fi Direct method, over wpa_supplicant's socket and D-Bus, and the band it picks."""

import json
import unittest
import unittest.mock as mock
from typing import List, Optional, Set

from tests.integration import fakeworld
from tests.integration.base import HOME_24GHZ, PHONE, FakeWorldTestCase
from tests.support import Body, BusReply, FakeBus, FakeWpaSupplicant, variant
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import wpa
from twinfi_cli.net.strategies import p2p_group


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
            fakeworld.save(self.root, data)
            sysfs.mkdir(parents=True, exist_ok=True)
            (sysfs / "operstate").write_text("up\n")
        if verb == "P2P_GROUP_REMOVE":
            if not sysfs.exists():
                return "FAIL\n"  # as wpa_supplicant answers for a group that is already gone
            data = self.world
            data["ifaces"].pop(args[0], None)
            fakeworld.save(self.root, data)
            for child in sysfs.glob("*"):
                child.unlink()
            sysfs.rmdir()
        return self.wpa.default(command)


class WifiDirectTests(WifiDirectWorld):
    """Real case: Intel card on a campus network's DFS channel 128; the hotspot gets a channel of its own."""

    def test_people_need_hostapd(self) -> None:
        self.twinfi("people", "add", "Ana")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("they need hostapd", "".join(self.running().notes))
        self.assertIn("they need hostapd", json.loads(self.twinfi("people", "show", "Ana", "--json")[1])["problem"])
        self.assertIn("they need hostapd", self.twinfi("people", "add", "Bo")[1])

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
        self.assertEqual(len(self.world["iptables"]), 7)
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
        wait = p2p_group._wait_for_group
        with mock.patch.object(p2p_group, "_wait_for_group", lambda phy, before: wait(phy, before, timeout=0)):
            code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("didn't start the Wi-Fi Direct group", err)
        self.assertEqual(self.wpa.networks, {})  # twinfi's network and wpa_supplicant's copy
        self.assertEqual(self.world["iptables"], [])
        self.assertIsNone(self.state())

    def test_failure_after_the_group_started_removes_it(self) -> None:
        with mock.patch.object(p2p_group, "share_connection", side_effect=SetupError("dnsmasq failed")):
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


class OneStationCardTests(WifiDirectWorld):
    """Real case (#80): an Intel card next to a 2.4 GHz network, where hostapd doesn't start. NetworkManager
    can't have its virtual interface there, which took 10 seconds to find out."""

    link = HOME_24GHZ
    world_extra = {"hostapd_fails": True}

    def test_falls_back_to_wifi_direct_without_trying_networkmanager(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "p2p")
        self.assertIn("nmcli was skipped (NetworkManager needs a second station interface", out)
        self.assertNotIn("nmcli:", err)
        self.assertEqual(self.world["nm"], {})
        self.twinfi("stop")

    def test_asking_for_it_says_why_not(self) -> None:
        code, _, err = self.twinfi("start", "--method", "nmcli")
        self.assertEqual(code, 1)
        self.assertIn("the card allows only one", err)
        self.assertIsNone(self.state())

    def test_detect_says_so_too(self) -> None:
        data = self.detect_json()
        self.assertFalse(data["capability"]["two_stations"])
        self.assertIn("allows only one", data["methods"]["nmcli"])


class OneStationWithoutHostapdTests(FakeWorldTestCase):
    phy = "iw/intel_no_p2p_channel.txt"

    def test_the_error_names_what_to_install(self) -> None:
        real = shell.have
        with mock.patch.object(shell, "have", lambda name: name != "hostapd" and real(name)):
            code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("hostapd not installed", err)
        self.assertIn("nmcli: NetworkManager needs a second station interface", err)


class TwoStationsCardTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def test_detect(self) -> None:
        data = self.detect_json()
        self.assertTrue(data["capability"]["two_stations"])
        self.assertEqual(data["methods"]["nmcli"], "ready")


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
        self.assertEqual(len(self.world["iptables"]), 7)  # the failed attempt left nothing behind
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
        fakeworld.save(self.root, data)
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
