import unittest
from typing import Dict

from tests import documents
from tests.support import FIXTURES, FakeShell, isolate_paths
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError, UsageError
from twinfi_cli.net import clients
from twinfi_cli.net.clients import Client, StationStats
from twinfi_cli.schema import LimitRecord
from twinfi_cli.state import HotspotState

PHONE = "aa:bb:cc:dd:ee:ff"
LAPTOP = "11:22:33:44:55:66"


def st(method: str = "hostapd") -> HotspotState:
    return HotspotState(
        method=method,
        base_interface="wlo1",
        ap_interface="wlo1_ap",
        ssid="S",
        channel=6,
        band="bg",
        same_channel_required=True,
    )


class ResolveTests(unittest.TestCase):
    clients_ = [
        Client(PHONE, "10.0.0.20", "phone"),
        Client(LAPTOP, "10.0.0.21", "10.0.0.20"),  # hostname chosen to look like another IP
        Client("77:88:99:aa:bb:cc", "10.0.0.22", "dup"),
        Client("77:88:99:aa:bb:cd", "10.0.0.23", "dup"),
    ]

    def test_mac_ip_hostname_precedence(self) -> None:
        self.assertEqual(clients.resolve(self.clients_, PHONE.upper()).mac, PHONE)
        self.assertEqual(clients.resolve(self.clients_, "10.0.0.20").mac, PHONE)  # IP beats spoofed hostname
        self.assertEqual(clients.resolve(self.clients_, "phone").mac, PHONE)

    def test_the_name_you_gave_comes_before_hostnames(self) -> None:
        named = [Client(PHONE, "10.0.0.20", "laptop", name="Mom's Phone"), Client(LAPTOP, "10.0.0.21", "laptop2")]
        self.assertEqual(clients.resolve(named, "mom's phone").mac, PHONE)
        renamed = [Client(PHONE, "10.0.0.20", "x", name="laptop2"), Client(LAPTOP, "10.0.0.21", "laptop2")]
        self.assertEqual(clients.resolve(renamed, "laptop2").mac, PHONE)  # a device can't take your name for another

    def test_ambiguous_hostname(self) -> None:
        with self.assertRaises(UsageError):
            clients.resolve(self.clients_, "dup")

    def test_unknown_and_empty(self) -> None:
        with self.assertRaises(UsageError):
            clients.resolve(self.clients_, "tablet")
        with self.assertRaises(UsageError):
            clients.resolve(self.clients_, " ")

    def test_disconnected_mac_still_resolves(self) -> None:
        self.assertEqual(clients.resolve([], "de:ad:be:ef:00:01").mac, "de:ad:be:ef:00:01")


class ParsingTests(unittest.TestCase):
    def test_station_dump(self) -> None:
        text = f"Station {PHONE.upper()} (on wlo1_ap)\n\tinactive time: 10 ms\nStation {LAPTOP} (on wlo1_ap)\n"
        self.assertEqual(list(clients.parse_station_dump(text)), [PHONE, LAPTOP])
        self.assertEqual(clients.parse_station_dump(text)[PHONE], StationStats())  # nothing reported

    def test_station_statistics_are_the_devices_view(self) -> None:
        text = (FIXTURES / "iw" / "station_dump.txt").read_text()
        stations = clients.parse_station_dump(text)
        self.assertEqual(
            stations["3a:1f:9c:22:6e:41"],
            # The hotspot sent ("tx") 1.2 GB: the device's download. "signal avg" is not "signal".
            StationStats(download_bytes=1203398811, upload_bytes=84213377, signal_dbm=-52, connected_seconds=1502),
        )
        self.assertEqual(stations["d4:6e:0e:11:9a:02"].signal_dbm, -78)  # lower case, the last block too

    def test_neigh(self) -> None:
        text = f"10.0.0.5 lladdr {PHONE.upper()} REACHABLE\n10.0.0.6 FAILED\n"
        self.assertEqual(clients.parse_neigh(text), {PHONE: "10.0.0.5"})


class ListTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        paths.RUN_DIR.mkdir()
        paths.DNSMASQ_LEASES.write_text(f"1 {PHONE} 10.0.0.20 phone *\n1 {LAPTOP} 10.0.0.21 gone *\n")

    def test_only_associated_stations_listed(self) -> None:
        FakeShell().on("hostapd_cli", stdout=f"{PHONE}\nflags=[AUTH]\n").install(self)
        state = st()
        state.client_limits = {PHONE: {"pref": 49152, "kbps": 500}}
        state.blocked = [PHONE]
        result = clients.list_clients(state)
        self.assertEqual(len(result), 1)
        self.assertEqual(
            result[0].to_dict(),
            documents.client(PHONE, ip="10.0.0.20", hostname="phone", limit_kbps=500, blocked=True),
        )

    def test_hostapd_says_who_the_radio_gives_the_numbers(self) -> None:
        sh = FakeShell().install(self)
        sh.on("hostapd_cli", stdout=f"{PHONE}\nflags=[AUTH][ASSOC]\n")
        dump = f"Station {PHONE} (on wlo1_ap)\n\ttx bytes:\t2000\n\tsignal:  \t-65 dBm\nStation {LAPTOP} (on wlo1_ap)\n"
        sh.on("iw", "dev", "wlo1_ap", "station", "dump", stdout=dump)
        result = clients.list_clients(st())
        self.assertEqual([c.mac for c in result], [PHONE])  # the laptop is still authenticating
        self.assertEqual((result[0].download_bytes, result[0].signal_dbm), (2000, -65))

    def test_falls_back_to_iw_and_neigh(self) -> None:
        sh = FakeShell().install(self)
        sh.on("hostapd_cli", rc=1)
        sh.on("iw", "dev", "wlo1_ap", "station", "dump", stdout="Station de:ad:be:ef:00:01 (on wlo1_ap)\n")
        sh.on("ip", "-4", "neigh", stdout="10.0.0.99 dev wlo1_ap lladdr de:ad:be:ef:00:01 STALE\n")
        result = clients.list_clients(st())
        self.assertEqual((result[0].mac, result[0].ip), ("de:ad:be:ef:00:01", "10.0.0.99"))

    def test_data_used_and_the_cap(self) -> None:
        sh = FakeShell().install(self)
        sh.on("hostapd_cli", rc=1)
        dump = f"Station {PHONE} (on wlo1_ap)\n\ttx bytes:\t2000\n\trx bytes:\t500\nStation {LAPTOP}\n"
        sh.on("iw", "dev", "wlo1_ap", "station", "dump", stdout=dump)
        state = st()
        state.capped = [PHONE]
        phone, laptop = clients.list_clients(state)
        self.assertEqual((phone.used_bytes, phone.capped, laptop.used_bytes, laptop.capped), (2500, True, None, False))
        # What the watcher counted since the start, never less than this connection.
        phone, laptop = clients.list_clients(state, used={PHONE: 9000, LAPTOP: 40})
        self.assertEqual((phone.used_bytes, laptop.used_bytes), (9000, 40))
        self.assertEqual(clients.list_clients(state, used={PHONE: 100})[0].used_bytes, 2500)

    def test_missing_leases_file(self) -> None:
        paths.DNSMASQ_LEASES.unlink()
        FakeShell().on("iw", "dev", "wlo1_ap", "station", "dump", stdout=f"Station {PHONE}\n").install(self)
        self.assertEqual(clients.list_clients(st("nmcli"))[0].ip, "")


def attached_already() -> FakeShell:
    """tc on an interface that has the clsact qdisc, in current kernels' words."""
    sh = FakeShell().on("tc", "qdisc", "show", stdout="qdisc clsact ffff: parent ffff:fff1")
    return sh.on("tc", "qdisc", "add", rc=2, stderr="Error: Exclusivity flag on, cannot modify.")


class ActionTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_hostapd_can_answer_the_boot_service(self) -> None:
        """hostapd answers at a socket of hostapd_cli's: in /tmp, by default, and the service has its own /tmp."""
        sh = FakeShell().on("hostapd_cli", stdout="OK").install(self)
        clients.disconnect(st(), PHONE, block=False)
        self.assertTrue(sh.called("hostapd_cli", "-s", str(paths.RUN_DIR), "-p"))

    def test_disconnect_hostapd(self) -> None:
        sh = FakeShell().on("hostapd_cli", stdout="OK").install(self)
        clients.disconnect(st(), PHONE, block=False)
        self.assertTrue(any("deauthenticate" in c for c in sh.calls))
        self.assertFalse(sh.called("iw"))

    def test_block_records_and_unblock(self) -> None:
        FakeShell().on("hostapd_cli", stdout="OK").install(self)
        state = st()
        clients.disconnect(state, PHONE, block=True)
        self.assertEqual(state.blocked, [PHONE])
        # Also in the file hostapd reads when it restarts.
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), f"{PHONE}\n")
        clients.unblock(state, PHONE)
        self.assertEqual(state.blocked, [])
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), "")

    def test_block_with_allowlist_leaves_and_rejoins_the_accept_list(self) -> None:
        sh = FakeShell().on("hostapd_cli", stdout="OK").install(self)
        state = st()
        state.allowed_macs = [PHONE]
        clients.disconnect(state, PHONE, block=True)
        self.assertTrue(any(c[-3:] == ["accept_acl", "DEL_MAC", PHONE] for c in sh.calls))
        clients.unblock(state, PHONE)
        self.assertTrue(any(c[-3:] == ["accept_acl", "ADD_MAC", PHONE] for c in sh.calls))
        sh.calls.clear()
        state.allowed_macs = []
        clients.unblock(state, PHONE)  # not allowlisted: must not be added to the accept list
        self.assertFalse(any("ADD_MAC" in c and "accept_acl" in c for c in sh.calls))

    def test_block_failure(self) -> None:
        FakeShell().on("hostapd_cli", stdout="FAIL").install(self)
        with self.assertRaises(SetupError):
            clients.disconnect(st(), PHONE, block=True)

    def test_disconnect_falls_back_to_iw(self) -> None:
        sh = FakeShell().on("hostapd_cli", stdout="FAIL").install(self)
        clients.disconnect(st(), PHONE, block=False)
        self.assertTrue(sh.called("iw", "dev", "wlo1_ap", "station", "del", PHONE))

    def test_block_without_hostapd_drops_all_it_sends_and_gets(self) -> None:
        sh = FakeShell().install(self)
        state = st("nmcli")
        clients.disconnect(state, PHONE, block=True)
        clients.disconnect(state, LAPTOP, block=True)
        clients.disconnect(state, PHONE, block=True)  # blocked already: only sent away again
        self.assertEqual(state.blocked, [PHONE, LAPTOP])
        self.assertEqual(state.block_filters, {PHONE: clients.BLOCK_BASE, LAPTOP: clients.BLOCK_BASE + 1})
        added = [" ".join(call) for call in sh.matching("tc", "filter", "add")]
        self.assertEqual(len(added), 4)
        # Every protocol, so it can't finish joining either, and before pauses, which let DHCP through.
        self.assertTrue(all("protocol all" in call and "drop/drop" in call for call in added), added)
        self.assertLess(max(state.block_filters.values()), clients.PAUSE_BASE)
        self.assertEqual(len(sh.matching("iw", "dev", "wlo1_ap", "station", "del", PHONE)), 2)
        clients.unblock(state, PHONE)
        clients.unblock(state, PHONE)  # not blocked: nothing to do
        self.assertEqual((state.blocked, list(state.block_filters)), ([LAPTOP], [LAPTOP]))
        clients.clear_filters(state)
        self.assertEqual(state.block_filters, {})

    def test_a_device_that_left_is_blocked_all_the_same(self) -> None:
        FakeShell().on("iw", "dev", rc=254, stderr="No such file or directory").install(self)
        state = st("p2p")
        clients.disconnect(state, PHONE, block=True)
        self.assertEqual(state.blocked, [PHONE])

    def test_a_blocked_device_that_joins_again_doesnt_count_and_is_sent_away(self) -> None:
        dump = f"Station {PHONE} (on wlo1_ap)\nStation {LAPTOP} (on wlo1_ap)\n"
        sh = FakeShell().on("iw", "dev", "wlo1_ap", "station", "dump", stdout=dump).install(self)
        state = st("nmcli")
        self.assertEqual((clients.keep_out(state), sh.calls), ([], []))  # nothing blocked: not even a look
        state.blocked, state.block_filters = [PHONE], {PHONE: clients.BLOCK_BASE}
        self.assertEqual(list(clients.stations(state)), [LAPTOP])
        self.assertEqual(clients.keep_out(state), [PHONE])
        self.assertEqual(len(sh.matching("iw", "dev", "wlo1_ap", "station", "del")), 1)

    def test_a_block_that_fails_leaves_nothing(self) -> None:
        FakeShell().on("tc", "filter", "add", rc=2, stderr="unknown filter flower").install(self)
        state = st("nmcli")
        with self.assertRaisesRegex(SetupError, "Could not block"):
            clients.disconnect(state, PHONE, block=True)
        self.assertEqual((state.blocked, state.block_filters), ([], {}))

    def test_allocate_pref_is_unique(self) -> None:
        limits: Dict[str, LimitRecord] = {}
        for i in range(20):
            mac = f"aa:bb:cc:dd:ee:{i:02x}"
            limits[mac] = {"pref": clients.allocate_pref(limits, mac), "kbps": 1}
        self.assertEqual(len({v["pref"] for v in limits.values()}), 20)
        self.assertEqual(clients.allocate_pref(limits, "aa:bb:cc:dd:ee:00"), clients.PREF_BASE)

    def test_set_and_clear_limit(self) -> None:
        sh = attached_already().install(self)
        state = st()
        clients.set_limit(state, PHONE, 800)
        clients.set_limit(state, LAPTOP, 400)
        self.assertEqual(state.client_limits[PHONE], {"pref": 49152, "kbps": 800})
        self.assertEqual(state.client_limits[LAPTOP]["pref"], 49153)
        added = sh.matching("tc", "filter", "add")
        self.assertIn("800kbit", added[0])
        self.assertTrue(clients.clear_limit(state, PHONE))
        self.assertFalse(clients.clear_limit(state, PHONE))

    def test_a_capped_device_runs_no_faster_than_the_cap(self) -> None:
        FakeShell().install(self)
        state = st()
        self.assertEqual(clients.effective_kbps(state, PHONE, None), None)
        self.assertEqual(clients.effective_kbps(state, PHONE, 5000), 5000)
        state.capped = [PHONE]
        self.assertEqual(clients.effective_kbps(state, PHONE, None), clients.CAPPED_KBPS)
        self.assertEqual(clients.effective_kbps(state, PHONE, 5000), clients.CAPPED_KBPS)
        self.assertEqual(clients.effective_kbps(state, PHONE, 100), 100)  # a lower limit of its own stays
        self.assertEqual(clients.apply_kbps(state, PHONE, 5000), clients.CAPPED_KBPS)
        self.assertEqual(clients.saved_kbps(state.client_limits, PHONE), clients.CAPPED_KBPS)
        state.capped = []
        self.assertIsNone(clients.apply_kbps(state, PHONE, None))
        self.assertNotIn(PHONE, state.client_limits)

    def test_stop_removes_the_limits(self) -> None:
        sh = FakeShell().install(self)
        state = st("nmcli-single")
        state.ap_interface = state.base_interface
        state.client_limits = {PHONE: {"pref": 49152, "kbps": 800}}
        clients.clear_filters(state)
        self.assertEqual(state.client_limits, {})
        self.assertTrue(sh.matching("tc", "filter", "del"))
        # On the WiFi interface itself, the clsact qdisc twinfi added goes too.
        self.assertTrue(sh.called("tc", "qdisc", "del", "dev", "wlo1", "clsact"))

    def test_pause_and_resume(self) -> None:
        sh = attached_already().install(self)
        state = st()
        state.gateway = "192.168.42.1"
        clients.pause(state, PHONE)
        clients.pause(state, LAPTOP)
        self.assertEqual(state.paused, {PHONE: clients.PAUSE_BASE, LAPTOP: clients.PAUSE_BASE + 3})
        added = [" ".join(call) for call in sh.matching("tc", "filter", "add")][:7]
        # DHCP first, so the device stays connected; then no IP either way. Nothing touches the
        # rest (EAPOL, ARP), and it all comes before the speed limits.
        self.assertEqual(
            [("pass/pass" in call, "drop/drop" in call) for call in added], [(True, False)] * 3 + [(False, True)] * 4
        )
        self.assertEqual({call.split("protocol ")[1].split()[0] for call in added}, {"ip", "ipv6"})
        self.assertLess(max(state.paused.values()) + 2, clients.PREF_BASE)
        # DHCP with this computer only: port 67 elsewhere would be a way out.
        passed = [call for call in added if "pass/pass" in call]
        self.assertIn("dst_ip 255.255.255.255", passed[0])
        self.assertTrue("dst_ip 192.168.42.1" in passed[1] and "src_ip 192.168.42.1" in passed[2], passed)
        clients.resume(state, PHONE)
        clients.resume(state, PHONE)  # not paused: nothing to do
        self.assertEqual(state.paused, {LAPTOP: clients.PAUSE_BASE + 3})
        clients.clear_filters(state)
        self.assertEqual(state.paused, {})

    def test_a_pause_asks_networkmanagers_hotspot_for_its_address(self) -> None:
        for out, passes in (("5: wlo1    inet 10.42.0.1/24 brd 10.42.0.255 scope global wlo1", 3), ("", 1)):
            sh = FakeShell().on("ip", "-4", stdout=out).install(self)
            state = st("nmcli")
            state.gateway = None
            clients.pause(state, PHONE)
            passed = [" ".join(call) for call in sh.matching("tc", "filter", "add") if "pass/pass" in call]
            self.assertEqual(len(passed), passes)  # unknown: only what the device asks everyone
            self.assertEqual(sum("10.42.0.1 " in call for call in passed), passes - 1)

    def test_a_pause_that_fails_leaves_nothing(self) -> None:
        sh = FakeShell().on("tc", "filter", "add", rc=2, stderr="unknown filter flower").install(self)
        state = st()
        with self.assertRaisesRegex(SetupError, "pause"):
            clients.pause(state, PHONE)
        self.assertEqual(state.paused, {})
        self.assertEqual(len(sh.matching("tc", "filter", "del")), 18)  # before, and after the failure

    def test_limit_errors(self) -> None:
        FakeShell().on("tc", "qdisc", rc=2, stderr="no clsact").install(self)
        with self.assertRaises(UsageError):
            clients.set_limit(st(), PHONE, 0)
        with self.assertRaises(SetupError):
            clients.set_limit(st(), PHONE, 10)

    def test_limit_filter_failure_cleans_up(self) -> None:
        sh = FakeShell().on("tc", "filter", "add", rc=2, stderr="unknown filter flower").install(self)
        state = st()
        with self.assertRaises(SetupError):
            clients.set_limit(state, PHONE, 10)
        self.assertEqual(state.client_limits, {})
        self.assertTrue(sh.called("tc", "filter", "del"))


if __name__ == "__main__":
    unittest.main()
