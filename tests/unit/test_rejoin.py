"""Finding the lost Wi-Fi again while the hotspot runs, as phones do."""

import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import Dict, List, Optional, cast

from tests.unit.service_helpers import make_state
from twinfi_cli.core import paths, shell
from twinfi_cli.hw import capability, interfaces
from twinfi_cli.hw.interfaces import StaLink
from twinfi_cli.net import nm
from twinfi_cli.services import rejoin

IFACE = make_state().base_interface
SCAN = """BSS aa:bb:cc:dd:ee:01(on wlan0) -- associated
\tlast seen: 12 ms ago
\tfreq: 2462.0
\tsignal: -40.00 dBm
\tSSID: Caf\\xc3\\xa9
\tRSN:\t * Version: 1
BSS aa:bb:cc:dd:ee:02(on wlan0)
\tfreq: 5180
\tsignal: -71.00 dBm
\tSSID:
BSS aa:bb:cc:dd:ee:03(on wlan0)
\tfreq: 2412
\tsignal: 60/100
\tSSID: By percent
"""


class ScanTests(unittest.TestCase):
    FOUND = [StaLink("Café", 2462, -40), StaLink("", 5180, -71), StaLink("By percent", 2412)]
    BUSY = shell.Result([], 240, "", "command failed: Device or resource busy (-16)")

    def scan(self, *results: shell.Result) -> Optional[List[StaLink]]:
        with mock.patch.object(shell, "run", side_effect=results) as self.ran:
            return interfaces.scan("wlan0", "Café")

    def test_networks_by_name_channel_and_strength(self) -> None:
        self.assertEqual(self.scan(shell.Result([], 0, SCAN, "")), self.FOUND)
        # The empty name asks all; the other one finds that network also when it hides its name.
        self.assertEqual(self.ran.call_args.args[0], ["iw", "dev", "wlan0", "scan", "ssid", "", "Café"])

    def test_someone_else_scans(self) -> None:
        self.assertEqual(self.scan(self.BUSY, shell.Result([], 0, SCAN, "")), self.FOUND)
        self.assertEqual(self.ran.call_args.args[0], ["iw", "dev", "wlan0", "scan", "dump"])

    def test_a_card_that_cannot_now(self) -> None:
        self.assertIsNone(self.scan(shell.Result([], 161, "", "command failed: Operation not supported (-95)")))
        self.assertIsNone(self.scan(self.BUSY, shell.Result([], 0, "", "")))  # the hotspot is what keeps it busy


class PermanentMacTests(unittest.TestCase):
    def test_the_cards_own_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(paths, "SYSFS_NET", Path(tmp)):
            self.assertEqual(interfaces.permanent_mac("wlan0"), "")
            (Path(tmp) / "wlan0" / "phy80211").mkdir(parents=True)
            (Path(tmp) / "wlan0" / "phy80211" / "macaddress").write_text("02:00:00:00:00:aa\n")
            self.assertEqual(interfaces.permanent_mac("wlan0"), "02:00:00:00:00:aa")


class NetworkManagerTests(unittest.TestCase):
    LOST = "53 (The Wi-Fi network could not be found)"

    def known(self, device: str, *more: str) -> Optional[Dict[str, str]]:
        with mock.patch.object(shell, "out", side_effect=[device, *more]) as self.out:
            with mock.patch.object(interfaces, "permanent_mac", return_value="02:00:00:00:00:aa"):
                return nm.joins_by_itself("wlan0")

    def test_not_when_the_user_turned_it_off(self) -> None:
        self.assertEqual(self.known("30 (disconnected)\n39 (Device disconnected by user or client)\nyes"), {})
        self.assertEqual(self.known(f"30 (disconnected)\n{self.LOST}\nno"), {})
        self.assertEqual(self.known(f"20 (unavailable)\n{self.LOST}\nyes"), {})  # its Wi-Fi switch

    def test_where_it_has_no_say(self) -> None:
        self.assertIsNone(self.known(""))
        self.assertIsNone(self.known("10 (unmanaged)\n0 (No reason given)\nno"))

    def test_saved_networks(self) -> None:
        device = f"30 (disconnected)\n{self.LOST}\nyes"
        listed = "u1:802-11-wireless\nu2:802-3-ethernet\n" + "".join(f"u{n}:802-11-wireless\n" for n in range(3, 8))
        shown = "\n\n".join(
            f"connection.uuid:{uuid}\nconnection.autoconnect:{auto}\nconnection.interface-name:{card}\n"
            f"802-11-wireless.ssid:{name}\n802-11-wireless.mode:{mode}\n802-11-wireless.mac-address:{mac}"
            for uuid, auto, card, name, mode, mac in (
                ("u1", "yes", "wlan1", "a: b", "infrastructure", ""),  # another card's
                ("u3", "no", "", "Not by itself", "infrastructure", ""),
                ("u4", "yes", "", "Own hotspot", "ap", ""),
                ("u5", "yes", "wlan0", "a: b", "infrastructure", "02:00:00:00:00:AA"),
                ("u6", "yes", "", "Café", "", ""),
                ("u7", "yes", "", "Tied to another card", "infrastructure", "02:00:00:00:00:BB"),
            )
        )
        self.assertEqual(self.known(device, listed, shown), {"a: b": "u5", "Café": "u6"})
        self.assertEqual(self.out.call_args.args[0][-6:], ["u1", "u3", "u4", "u5", "u6", "u7"])
        self.assertEqual(self.known(device, "u2:802-3-ethernet\n"), {})


class RejoinTests(unittest.TestCase):
    """The hotspot of make_state() is on channel 6 (2437 MHz), and was started on the Wi-Fi "Home"."""

    def setUp(self) -> None:
        self.rejoin = rejoin.Rejoin()
        self.seen: Optional[List[StaLink]] = []
        self.known: Optional[Dict[str, str]] = {"Home": "u-home", "Office": "u-office"}
        self.scans: List[float] = []
        self.now = 0.0
        self.join = self.patch(nm, "join_wifi", mock.Mock())
        self.join_any = self.patch(nm, "join_any_wifi", mock.Mock())
        self.patch(nm, "joins_by_itself", lambda _iface: self.known)
        self.patch(capability, "probe", lambda _iface: mock.Mock(ap_frequencies=[2412, 2437, 2462, 5180]))
        self.patch(interfaces, "scan", self.scan)

    def patch(self, where: object, name: str, new: object) -> mock.Mock:
        patcher = mock.patch.object(where, name, new)
        self.addCleanup(patcher.stop)
        return cast(mock.Mock, patcher.start())

    def scan(self, iface: str, *_names: str) -> Optional[List[StaLink]]:
        self.assertEqual(iface, IFACE)
        self.scans.append(self.now)
        return self.seen

    def look(self, until: float, linked: bool = False, makes_room: bool = True, **state: object) -> Optional[str]:
        """Look every 5 seconds, as the watcher does, up to ``until`` or the first reason to make room."""
        while self.now < until:
            self.now += 5
            why = self.rejoin.look(make_state(**state), linked, self.now)
            if why:
                if makes_room:
                    self.rejoin.made_room(IFACE, self.now)
                return why
        return None

    def test_it_stays_up_and_looks_less_and_less_often(self) -> None:
        self.assertIsNone(self.look(1000))
        gaps = [b - a for a, b in zip(self.scans, self.scans[1:], strict=False)]
        self.assertEqual(self.scans[0], 5 + rejoin.LOST_GRACE)
        self.assertEqual(gaps[:4], [40, 80, 160, 160])

    def test_it_makes_room_once_the_wifi_is_there(self) -> None:
        self.assertIsNone(self.look(60))
        self.seen = [StaLink("Neighbour", 2412, -30), StaLink("Home", 2462, -60)]
        self.assertEqual(self.look(600), "your WiFi 'Home' is back, on channel 11")
        self.join.assert_called_once_with(IFACE, "u-home")

    def test_any_saved_network_will_do(self) -> None:
        self.seen = [StaLink("Office", 5180, -50)]
        self.assertIn("'Office'", self.look(60) or "")

    def test_the_one_it_was_on_comes_first(self) -> None:
        self.seen = [StaLink("Office", 5180, -30), StaLink("Home", 2462, -80)]
        self.assertIn("'Home'", self.look(60) or "")

    def test_one_that_does_not_connect_gives_way_to_another(self) -> None:
        self.seen = [StaLink("Home", 2462, -90)]
        self.look(60)
        self.seen.append(StaLink("Office", 5180, -40))
        self.assertIn("'Office'", self.look(1000) or "")

    def test_another_network_only_where_the_hotspot_can_follow(self) -> None:
        self.seen = [StaLink("Office", 5500, -40)]  # radar
        self.assertIsNone(self.look(1000))
        self.seen.append(StaLink("Home", 5500, -60))  # this computer's internet comes first
        self.assertIn("'Home'", self.look(2000) or "")

    def test_a_network_forgotten_or_not_joined_by_itself(self) -> None:
        self.known = {"Office": "u-office"}
        self.seen = [StaLink("Home", 2462, -60)]
        self.assertIsNone(self.look(1000))

    def test_without_networkmanager(self) -> None:
        """What runs the Wi-Fi joins by itself; that the user disconnected it isn't known, but likely in the end."""
        self.known = None
        self.seen = [StaLink("Home", 2462, -60), StaLink("Office", 2412, -30)]
        for _ in range(rejoin.TRIES_UNKNOWN):
            self.assertIn("'Home'", self.look(20000) or "")
        self.assertIsNone(self.look(40000))
        self.join.assert_not_called()

    def test_on_the_hotspots_own_channel_nothing_has_to_move(self) -> None:
        self.seen = [StaLink("Home", 2437, -60)]
        self.assertIsNone(self.look(30))
        self.join.assert_called_once_with(IFACE, "u-home")
        self.assertIn("'Home'", self.look(200) or "")  # it didn't help: make room after all

    def test_when_making_room_does_not_help_it_waits_longer(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        moves: List[float] = []
        for _ in range(6):
            self.assertIsNotNone(self.look(20000, sta_ssid_at_start=None if moves else "Home"))
            moves.append(self.now)
        gaps = [b - a for a, b in zip(moves, moves[1:], strict=False)]
        self.assertEqual(gaps, [300, 600, 1200, 2400, 3600])

    def test_when_the_hotspot_cannot_be_stopped_now(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        self.assertIsNotNone(self.look(60, makes_room=False))
        self.assertTrue(self.rejoin.leaving)
        self.rejoin.not_now()
        self.assertFalse(self.rejoin.leaving)
        before = self.now
        self.assertIsNotNone(self.look(60))
        self.assertEqual(self.now, before + 5)

    def test_back_on_the_wifi_it_begins_anew(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        self.look(60)
        self.look(self.now + 5, linked=True)
        self.assertFalse(self.rejoin.leaving)
        began = self.now
        self.assertIsNotNone(self.look(began + 100))
        self.assertEqual(self.now, began + 5 + rejoin.LOST_GRACE)

    def test_a_card_that_cannot_look_makes_room_now_and_then(self) -> None:
        self.seen = None
        self.assertEqual(self.look(1000), rejoin.LOST)
        self.assertEqual(len(self.scans), rejoin.BLIND_AFTER)  # one that fails says nothing
        first = self.now
        self.look(20000, sta_ssid_at_start=None)
        self.assertEqual(self.now - first, 300)

    def test_a_wifi_turned_off_is_left_alone(self) -> None:
        self.known = {}
        self.assertIsNone(self.look(1000))
        self.assertEqual(self.scans, [])

    def test_a_hotspot_started_without_wifi(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        self.assertIsNone(self.look(1000, sta_ssid_at_start=None))
        self.assertEqual(self.scans, [])
        at_boot = {"wifi": ""}  # the service waited for one, in vain
        self.assertIn("'Home'", self.look(2000, sta_ssid_at_start=None, start_options=at_boot) or "")

    def test_a_hotspot_restarted_while_the_wifi_was_away(self) -> None:
        self.seen = [StaLink("Office", 2412, -30), StaLink("Home", 2462, -60)]
        restarted = {"wifi": "Home"}
        self.assertIn("'Home'", self.look(60, sta_ssid_at_start=None, start_options=restarted) or "")

    def test_of_a_router_on_two_channels_the_one_nothing_has_to_move_for(self) -> None:
        self.seen = [StaLink("Home", 5180, -40), StaLink("Home", 2437, -60)]
        self.assertIsNone(self.look(30))
        self.join.assert_called_once_with(IFACE, "u-home")

    def test_of_a_router_on_two_channels_the_one_the_hotspot_can_use(self) -> None:
        self.seen = [StaLink("Home", 5500, -40), StaLink("Home", 2462, -70)]
        self.assertEqual(self.look(60), "your WiFi 'Home' is back, on channel 11")

    def test_each_network_is_asked_for_on_the_hotspots_channel_first(self) -> None:
        self.seen = [StaLink("Office", 2437, -88)]
        self.assertIsNone(self.look(30))
        self.seen = [StaLink("Home", 2437, -60)]
        self.assertIsNone(self.look(80))
        self.assertEqual([call.args[1] for call in self.join.call_args_list], ["u-office", "u-home"])

    def test_blind_and_without_a_name_networkmanager_chooses(self) -> None:
        self.seen = None
        self.assertEqual(self.look(1000, sta_ssid_at_start=None, start_options={"wifi": ""}), rejoin.LOST)
        self.join_any.assert_called_once_with(IFACE)
        self.join.assert_not_called()

    def test_blind_without_networkmanager(self) -> None:
        self.seen, self.known = None, None
        self.assertEqual(self.look(1000), rejoin.LOST)
        self.join_any.assert_not_called()

    def test_a_name_that_is_not_utf8(self) -> None:
        """iw's odd byte is shown as U+FFFD; NetworkManager guesses the letter, or says "?"."""
        for shown in ("Caf\u00e9", "Caf?"):
            with self.subTest(shown=shown):
                self.rejoin, self.now = rejoin.Rejoin(), 0.0
                self.known = {"Office": "u-office", shown: "u-cafe"}
                self.seen = [StaLink("Office", 2462, -30), StaLink("Caf\ufffd", 2462, -60)]
                self.assertIsNotNone(self.look(60, sta_ssid_at_start="Caf\ufffd"))
                self.join.assert_called_with(IFACE, "u-cafe")

    def test_a_stop_that_failed_for_another_reason_changes_nothing(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        self.look(60)
        self.rejoin.leaving = False  # the hotspot is up again, without the Wi-Fi
        self.rejoin.not_now()
        first = self.now
        self.look(1000)
        self.assertEqual(self.now - first, rejoin.RETRY_MIN)

    def test_only_where_the_hotspot_is_in_the_way(self) -> None:
        self.seen = [StaLink("Home", 2462, -60)]
        self.assertIsNone(self.look(500, same_channel_required=False))
        self.assertIsNone(self.look(1000, ap_interface=IFACE))  # it uses the Wi-Fi's own interface
        self.assertEqual(self.scans, [])


if __name__ == "__main__":
    unittest.main()
