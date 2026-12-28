"""What slows the hotspot: found in the settings and the radio, with something to do about it."""

from __future__ import annotations

import time
import unittest
import unittest.mock as mock
import urllib.error
from typing import List, Optional

from tests import documents
from tests.support import isolate_paths
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.hw import capability, interfaces
from twinfi_cli.hw.bands import BandCapability
from twinfi_cli.hw.interfaces import StaLink
from twinfi_cli.net import nm, speed
from twinfi_cli.net.channels import Channel
from twinfi_cli.net.strategies.base import HELD_BACK_NOTE
from twinfi_cli.schema import ClientJson, Finding, HotspotJson, StatusConfig
from twinfi_cli.services import slow
from twinfi_cli.services.slow import Facts, Neighbour

PHONE, TV = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
WIFI_24, WIFI_5 = StaLink("Home", 2437, -50), StaLink("Home", 5180, -50)


def card(*frequencies: int) -> capability.HardwareCapability:
    wide = BandCapability(ht40=True, vht=True)
    return capability.HardwareCapability(
        "wlo1", "phy0", True, True, True, False, 2, ap_frequencies=list(frequencies), bands={"a": wide}
    )


def facts(
    hotspot: Optional[HotspotJson] = None,
    clients: Optional[List[ClientJson]] = None,
    config: Optional[StatusConfig] = None,
    neighbours: Optional[List[Neighbour]] = None,
    link: Optional[StaLink] = None,
    uplink: str = "eth0",
    frequencies: List[int] = [2412, 2437, 2462, 5180],  # noqa: B006 - never changed
    total: Optional[int] = None,
) -> Facts:
    hotspot = hotspot or documents.hotspot(tied=False, channel=36, band="a", width=80)
    status = documents.status(
        hotspot=hotspot, clients=clients or [], config=config, total_cap_bytes=total, total_cap_used_bytes=total
    )
    return Facts(status, hotspot, uplink, {"wlo1": link} if link else {}, neighbours or [], card(*frequencies))


def crowd(channel: Channel, count: int, signal: int = 70) -> List[Neighbour]:
    return [Neighbour(f"N{i}", channel, signal, False) for i in range(count)]


class SpeedTest(unittest.TestCase):
    """What is measured, and which part that makes the slow one."""

    def causes(self, internet: Optional[float], phone: float, tv: float = 0.0, **more: int) -> List[str]:
        given = facts(clients=[documents.client(PHONE, name="Phone", **more), documents.client(TV)])  # type: ignore[arg-type]
        devices = {PHONE: phone, **({TV: tv} if tv else {})}
        given.speed = {"internet_mbps": internet, "devices": devices, "problem": None}
        return [f["cause"] for f in slow.findings(given)]

    def test_which_part_is_slow(self) -> None:
        self.assertEqual(self.causes(20, 300), ["slow-internet"])
        self.assertEqual(self.causes(300, 20), ["slow-link"])
        self.assertEqual(self.causes(50, 300, 20), ["slow-internet", "slow-link"])
        self.assertEqual(self.causes(90, 100), [])
        self.assertEqual(self.causes(None, 20), ["no-speed"])
        self.assertEqual(self.causes(None, 1), ["no-speed", "slow-link"])
        self.assertEqual(self.causes(300, 2, limit_kbps=2000), ["limit"], "said twice")

    def test_only_the_device_asked_about(self) -> None:
        given = facts(clients=[documents.client(PHONE), documents.client(TV)])
        given.speed = {"internet_mbps": 100, "devices": {PHONE: 20, TV: 400}, "problem": None}
        self.assertEqual([f["cause"] for f in slow.findings(given, PHONE)], ["slow-link"])

    def rate(self, clock: List[float], *parts: int) -> float:
        left = iter([bytes(count) for count in parts])
        with mock.patch("twinfi_cli.net.speed.time.monotonic", side_effect=clock):
            return speed._rate(lambda _size: next(left), 50_000_000)

    def test_the_slow_start_of_a_download_is_left_out(self) -> None:
        # 1 MB while it speeds up, then 5 MB a second.
        self.assertEqual(self.rate([0, 0.4, 0.9, 1.4, 5.4], 1_000_000, 2_500_000, 2_500_000, 20_000_000), 40.0)
        # A fast one, over in less than a second: 15 MB in 0.3 s, then 35 MB in 0.35 s.
        self.assertEqual(self.rate([0, 0.3, 0.65, 0.65], 15_000_000, 35_000_000, 0), 800.0)
        self.assertEqual(self.rate([0, 0.2, 0.2], 1_000_000, 0), 40.0)  # there is nothing else
        with self.assertRaises(SetupError):
            self.rate([0, 1], 0)

    def test_the_download_as_asked_for(self) -> None:
        answer = mock.MagicMock()
        answer.__enter__.return_value.read1.side_effect = [bytes(1000), b""]
        for metered, size in ((False, speed.DOWNLOAD), (True, speed.DOWNLOAD_METERED)):
            answer.__enter__.return_value.read1.side_effect = [bytes(1000), b""]
            with mock.patch("twinfi_cli.net.speed.urllib.request.urlopen", return_value=answer) as urlopen:
                speed.internet(metered)
            self.assertTrue(urlopen.call_args[0][0].full_url.endswith(f"bytes={size}"))
            self.assertEqual(urlopen.call_args[0][0].headers, {"User-agent": "twinfi"})
        with mock.patch("twinfi_cli.net.speed.urllib.request.urlopen", side_effect=urllib.error.URLError("no route")):
            self.assertRaisesRegex(SetupError, "no route", speed.internet, False)

    def test_a_download_that_never_answers(self) -> None:
        def download(_metered: bool) -> float:
            time.sleep(0.2)
            return 1.0

        with mock.patch.object(speed, "DEADLINE", 0.01), mock.patch.object(speed, "_download", side_effect=download):
            self.assertRaisesRegex(SetupError, "timed out", speed.internet, False)

    def test_a_slow_device_is_measured_too(self) -> None:
        """The radio takes no more packets for a while."""
        out = mock.Mock()
        out.sendto.side_effect = [1400, TimeoutError(), 1400, ConnectionRefusedError(), 1400]
        self.assertEqual(speed._send(out, "192.0.2.1", 5, 4200), 4200)

    def test_a_device(self) -> None:
        """Real packets, to nobody on this computer."""
        with (
            mock.patch.object(speed, "DEVICE_RAMP", (0.01, 14_000)),
            mock.patch.object(speed, "DEVICE_SECONDS", 0.05),
            mock.patch.object(speed, "DEVICE_BYTES", 140_000),
        ):
            rate = speed.device("127.0.0.1", mock.Mock(side_effect=[1000, 141_000]))
            self.assertTrue(rate is not None and rate > 1, rate)
            for counts in ([None, None], [1000, 1000], [1000, None]):
                self.assertIsNone(speed.device("127.0.0.1", mock.Mock(side_effect=counts)))
            with mock.patch.object(speed, "_send", side_effect=OSError(101, "Network is unreachable")):
                self.assertIsNone(speed.device("192.0.2.1", lambda: 1))

    def test_who_is_measured(self) -> None:
        clients = [
            documents.client(PHONE, ip="192.168.42.5"),
            documents.client(TV),  # no address yet
            documents.client("aa:00:00:00:00:01", ip="192.168.42.6", paused=True),
        ]
        status = documents.status(hotspot=documents.hotspot(), clients=clients)
        with (
            mock.patch.object(nm, "computer_metered", return_value=True),
            mock.patch.object(speed, "internet", return_value=5.0) as internet,
            mock.patch.object(speed, "device", return_value=80.0),
        ):
            measured = slow.measure(mock.Mock(), status)
            near = documents.client(PHONE, ip="192.168.42.5", cap_bytes=100_000_000, cap_used_bytes=70_000_000)
            self.assertEqual(slow.measure(mock.Mock(), {**status, "clients": [near]})["devices"], {})
            total = documents.status(clients=clients, total_cap_bytes=100_000_000, total_cap_used_bytes=70_000_000)
            self.assertEqual(slow.measure(mock.Mock(), total)["devices"], {})
        internet.assert_called_with(True)
        self.assertEqual(measured["devices"], {PHONE: 80.0})


class FindingsTest(unittest.TestCase):
    def find(self, given: Facts, *causes: str, device: Optional[str] = None) -> List[Finding]:
        found = slow.findings(given, device)
        self.assertEqual([f["cause"] for f in found], list(causes))
        return found

    def test_nothing(self) -> None:
        self.find(facts(clients=[documents.client(PHONE, signal_dbm=-50)]))
        self.find(facts(link=WIFI_5))  # its internet comes by cable

    def test_what_someone_set_comes_first(self) -> None:
        clients = [
            documents.client(PHONE, name="Phone", limit_kbps=1500, signal_dbm=-75),
            documents.client(TV, hostname="tv", capped=True, limit_kbps=256),
        ]
        given = facts(clients=clients)
        found = self.find(given, "limit", "data-cap", "weak-device")
        self.assertEqual([f["device"] for f in found], [PHONE, TV, PHONE])
        self.assertIn("1.5 Mbit/s", found[0]["detail"])
        self.assertIn("Phone", found[2]["title"])
        self.find(given, "data-cap", device=TV)
        self.find(facts(clients=[documents.client(PHONE, paused=True)]), "paused")

    def test_the_total_cap_is_one_finding(self) -> None:
        hotspot = documents.hotspot(tied=False, channel=36, band="a", capped=[PHONE, TV])
        clients = [documents.client(mac, capped=True, limit_kbps=256) for mac in (PHONE, TV)]
        found = self.find(facts(hotspot, clients, total=1000), "data-cap", device=PHONE)
        self.assertIsNone(found[0]["device"])

    def test_the_computers_own_wifi(self) -> None:
        self.find(facts(link=WIFI_5, uplink="wlo1"), "shared-radio")
        found = self.find(facts(link=StaLink("Home", 5180, -78), uplink="wlo1"), "weak-wifi", "shared-radio")
        self.assertIn("-78 dBm", found[0]["detail"])
        on_another_card = facts(uplink="wlan1")
        on_another_card.wifi["wlan1"] = StaLink(None, 5180, -78)
        self.find(on_another_card, "weak-wifi")

    def test_5ghz_is_offered_where_the_card_has_it(self) -> None:
        own = documents.hotspot(tied=False, channel=6)
        self.assertEqual(self.find(facts(own), "band")[0]["settings"], {"band": "a"})
        with_channel = facts(own, config=documents.status_config(channel="6"))
        self.assertEqual(self.find(with_channel, "band")[0]["settings"], {"band": "a", "channel": "auto"})
        saved = self.find(facts(own, config=documents.status_config(band="a")), "band")[0]
        self.assertEqual((saved["settings"], saved["fix"]), ({}, slow.RESTART))
        self.find(facts(own, frequencies=[2437]))
        other = documents.hotspot(tied=False, channel=6, profile="travel")
        self.assertEqual(self.find(facts(other), "band")[0]["settings"], {})  # they'd go to another profile

    def test_following_the_wifi_to_5ghz(self) -> None:
        tied = documents.hotspot(channel=6)
        self.find(facts(tied, link=WIFI_24))
        both = [Neighbour("Home", Channel(6, "bg"), 80, True), Neighbour("Home", Channel(36, "a"), 60, False)]
        found = self.find(facts(tied, link=WIFI_24, neighbours=both), "band")
        self.assertEqual(found[0]["settings"], {})
        self.assertIn("Home is on 5 GHz too", found[0]["fix"])
        both[1] = Neighbour("Home", Channel(100, "a"), 60, False)  # no hotspot can start there
        self.find(facts(tied, link=WIFI_24, neighbours=both))

    def test_the_faster_settings_are_held_back(self) -> None:
        held = documents.hotspot(tied=False, channel=36, band="a", width=20, notes=[HELD_BACK_NOTE])
        self.assertEqual(self.find(facts(held), "width")[0]["settings"], {"width": "wide"})
        saved = self.find(facts(held, config=documents.status_config(width="wide")), "width")[0]
        self.assertEqual((saved["settings"], saved["fix"]), ({}, slow.RESTART))
        self.find(facts({**held, "p2p_backend": "dbus"}))
        self.find(facts(documents.hotspot(tied=False, channel=165, band="a", width=20)))

    def test_a_crowded_channel(self) -> None:
        own = documents.hotspot(tied=False, channel=6)
        six = crowd(Channel(6, "bg"), 2) + crowd(Channel(7, "bg"), 2)

        def look(neighbours: List[Neighbour], *causes: str, config: Optional[StatusConfig] = None) -> List[Finding]:
            return self.find(facts(own, neighbours=neighbours, frequencies=[2412, 2437, 2462], config=config), *causes)

        found = look(six, "crowded")
        self.assertIn("restart", found[0]["fix"])
        found = look(six, "crowded", config=documents.status_config(channel="6"))
        self.assertEqual(found[0]["settings"], {"channel": "auto"})
        look(six[:3])
        look(crowd(Channel(6, "bg"), 9, signal=20))
        own["guest"] = {"interface": "g", "ssid": "N0", "subnet": "10.42.42.0/24", "gateway": "10.42.42.1"}
        look(crowd(Channel(6, "bg"), 4))  # one of them is the guest network
        own["guest"] = None
        look(crowd(Channel(11, "bg"), 9))
        look([Neighbour("S", Channel(6, "bg"), 90, False)] * 9)  # the hotspot itself
        look([n for c in (1, 6, 11) for n in crowd(Channel(c, "bg"), 5)])  # nowhere is better
        tied = facts(documents.hotspot(channel=6), link=WIFI_24, neighbours=six)
        self.assertIn("router", self.find(tied, "crowded")[0]["fix"])
        # Wi-Fi Direct follows the Wi-Fi by choice, and "auto" would again.
        direct = facts({**own, "method": "p2p"}, link=WIFI_24, neighbours=six, frequencies=[2412, 2437, 2462])
        self.assertEqual(self.find(direct, "crowded")[0]["settings"], {"channel": "1"})
        travel = documents.hotspot(tied=False, channel=6, profile="travel")
        found = self.find(facts(travel, neighbours=six, frequencies=[2412, 2437, 2462]), "crowded")
        self.assertIn("profile", found[0]["fix"])


class LookTest(unittest.TestCase):
    def test_off(self) -> None:
        self.assertIsNone(slow.look(documents.status()))

    def test_asks_the_radio(self) -> None:
        isolate_paths(self)
        (paths.SYSFS_NET / "wlo1" / "device").mkdir(parents=True)
        status = documents.status(hotspot=documents.hotspot(), interfaces=[documents.interface()])
        with (
            mock.patch.object(interfaces, "sta_link", return_value=WIFI_24),
            mock.patch.object(shell, "out", return_value="default via 10.0.0.1 dev wlo1 metric 600\n"),
            mock.patch.object(nm, "scan_names", return_value="*:2437 MHz:80:Home\n"),
            mock.patch.object(capability, "probe", return_value=card(2437)),
        ):
            found = slow.look(status)
        assert found is not None
        self.assertEqual((found.uplink, found.wifi, found.tied), ("wlo1", {"wlo1": WIFI_24}, WIFI_24))
        self.assertEqual(found.neighbours, [Neighbour("Home", Channel(6, "bg"), 80, True)])

    def test_the_best_default_route(self) -> None:
        isolate_paths(self)
        for card in ("wlo1", "eth0"):
            (paths.SYSFS_NET / card / "device").mkdir(parents=True)
        routes = "default via 10.0.0.1 dev wlo1 proto dhcp metric 600\ndefault via 10.1.0.1 dev eth0 metric 100\n"
        self.assertEqual(slow.default_interface(routes), "eth0")
        self.assertEqual(slow.default_interface("default dev tun0 scope link\n" + routes), "eth0")  # a VPN
        self.assertEqual(slow.default_interface(""), "")

    def test_names_with_colons(self) -> None:
        found = slow.parse_scan(" :5180 MHz:41:My\\:Net\\\\x\n :2412 MHz::Odd\nnonsense\n :5955 MHz:9:six\n : :5:x\n")
        self.assertEqual([(n.ssid, n.channel.band) for n in found], [("My:Net\\x", "a"), ("six", "6g")])

    def test_the_signal_of_a_link(self) -> None:
        link = "Connected to aa:bb:cc:dd:ee:ff (on wlo1)\n\tSSID: Home\n\tfreq: 5180.0\n"
        self.assertEqual(interfaces.parse_link(link), StaLink("Home", 5180, None))
        named = link.replace("Home", "Caf\\xc3\\xa9 \\x5cx41")
        self.assertEqual(interfaces.parse_link(named), StaLink("Café \\x41", 5180, None))
        self.assertEqual(interfaces.parse_link(link + "\tsignal: -61 dBm\n"), StaLink("Home", 5180, -61))
