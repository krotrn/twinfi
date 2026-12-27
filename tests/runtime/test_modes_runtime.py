"""The ways to run a hotspot next to a Wi-Fi connection, on virtual radios: this computer joins the Wi-Fi of the
fake internet, and phones reach the internet through it.

``WifiTest`` and ``NetworkManagerTest`` need a card on one channel at a time, as most laptops have
(TWINFI_LAB_CHANNELS=1); ``OwnChannelTest`` needs one that can be on two.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Dict, Optional, Sequence, cast

from tests.runtime.case import RuntimeCase, gateway, runtime, set_up, tear_down
from tests.runtime.lab import INET, LAB_DIR, SSID, Phone, inet, json_document, run, stays_false, wait_until
from twinfi_cli.net import nm
from twinfi_cli.schema import Detect, HotspotJson, StartJson

HOME, HOME_PASSWORD = "twinfi-home", "home-password"
HOME_GATEWAY, HOME_ADDRESS = "198.18.0.1", "198.18.0.2"
FREQUENCY = {1: 2412, 6: 2437, 11: 2462}

setUpModule = set_up
tearDownModule = tear_down


class WifiCase(RuntimeCase):
    """This computer is on a Wi-Fi network by the card the hotspot runs on, and online through it."""

    channels = 1
    own_address = f"{HOME_ADDRESS}/24"

    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.lab.channels, self.channels, "set the lab up with another TWINFI_LAB_CHANNELS")
        self.access_point: Optional[subprocess.Popen[bytes]] = None
        self.addCleanup(self.stop_wifi)
        inet("ip", "addr", "replace", f"{HOME_GATEWAY}/24", "dev", self.lab.home_if)
        self.wifi_on(6)
        self.join_wifi()

    # ── the Wi-Fi ─────────────────────────────────────────────────────────────

    def wifi_on(self, channel: int) -> None:
        """The router's hostapd, on ``channel``; one that ran before stops, as when it picks another channel."""
        self.stop_wifi()
        conf = LAB_DIR / "home-hostapd.conf"
        conf.write_text(
            f"interface={self.lab.home_if}\ndriver=nl80211\nssid={HOME}\nhw_mode=g\nchannel={channel}\nwpa=2\n"
            f"wpa_key_mgmt=WPA-PSK\nrsn_pairwise=CCMP\nwpa_passphrase={HOME_PASSWORD}\n",
            encoding="utf-8",
        )
        log = str(LAB_DIR / "home-hostapd.log")
        self.access_point = subprocess.Popen(["ip", "netns", "exec", INET, "hostapd", "-f", log, str(conf)])

    def stop_wifi(self) -> None:
        if self.access_point is not None:
            self.access_point.terminate()
            self.access_point.wait()
            self.access_point = None

    def join_wifi(self) -> None:
        conf, log = LAB_DIR / "own-wpa.conf", LAB_DIR / "own-wpa.log"
        conf.write_text(
            "ctrl_interface=DIR=/run/wpa_supplicant\nupdate_config=1\n"
            f'network={{\nssid="{HOME}"\npsk="{HOME_PASSWORD}"\nscan_ssid=1\n}}\n',
            encoding="utf-8",
        )
        supplicant = subprocess.Popen(
            ["wpa_supplicant", "-D", "nl80211", "-i", self.lab.ap_if, "-c", str(conf), "-f", str(log)]
        )
        self.addCleanup(run, ["ip", "addr", "flush", "dev", self.lab.ap_if], check=False)
        self.addCleanup(supplicant.wait)
        self.addCleanup(supplicant.terminate)
        wait_until(self.on_wifi, 40, "this computer to join the Wi-Fi")
        run(["ip", "addr", "replace", self.own_address, "dev", self.lab.ap_if])
        self.internet_by_wifi()

    def try_wifi_again(self) -> None:
        """What NetworkManager does by itself. wpa_supplicant alone waits longer after each failed try,
        up to minutes, and could miss the time the hotspot leaves the card to it."""
        run(["wpa_cli", "-p", "/run/wpa_supplicant", "-i", self.lab.ap_if, "select_network", "0"])

    def internet_by_wifi(self) -> None:
        """The way to the fake internet's servers is the Wi-Fi now, not the cable."""
        cable = ["via", "198.51.100.2", "dev", self.lab.up_if]
        for address in (self.lab.server_v4, self.lab.dns_v4):
            run(["ip", "route", "replace", f"{address}/32", "via", HOME_GATEWAY, "dev", self.lab.ap_if])
            self.addCleanup(run, ["ip", "route", "replace", f"{address}/32", *cable], check=False)

    def link(self) -> str:
        return run(["iw", "dev", self.lab.ap_if, "link"], check=False).stdout

    def on_wifi(self) -> bool:
        return f"SSID: {HOME}" in self.link()

    # ── the hotspot ───────────────────────────────────────────────────────────

    def start_as_it_likes(self, *options: str) -> HotspotJson:
        """No method asked for: twinfi picks the one for this card and this Wi-Fi."""
        document = cast(StartJson, json_document(self.twinfi("start", "--json", *options).stdout))
        return document["hotspot"]

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def channel_now(self) -> Optional[int]:
        found = self.status()["hotspot"]
        return found["channel"] if found is not None else None

    def phone_online_by_wifi(self, hotspot: HotspotJson) -> None:
        lease = self.phone.dhcp()
        self.assertEqual(lease.router, gateway(hotspot))
        seen = self.phone.fetch(self.lab.url(self.lab.server_v4))
        self.assertEqual(seen, HOME_ADDRESS, "the phone's traffic doesn't go out by the Wi-Fi")


@runtime
class WifiTest(WifiCase):
    """A card on one channel at a time: the hotspot shares the Wi-Fi's channel, and follows it."""

    def test_the_hotspot_shares_the_wifis_channel_and_follows_it(self) -> None:
        self.configure(channel="1")  # the card can't be there while it is on the Wi-Fi's
        detect = cast(Detect, json_document(self.twinfi("detect", "--json").stdout))
        self.assertTrue(detect["capability"]["ap_sta"])
        self.assertTrue(detect["capability"]["same_channel_required"])
        hotspot = self.start_as_it_likes()
        self.assertEqual((hotspot["method"], hotspot["channel"]), ("hostapd", 6))
        self.assertEqual(hotspot["sta_ssid_at_start"], HOME)
        self.assertTrue(self.on_wifi(), "the start dropped the Wi-Fi")
        self.phone.join()
        self.phone_online_by_wifi(hotspot)

        # The router goes off: the hotspot stays, while twinfi looks for the Wi-Fi now and then.
        self.stop_wifi()
        started = hotspot["started_at"]
        self.assertTrue(stays_false(lambda: self.hotspot()["started_at"] != started, 60), "it was started again")
        self.assertEqual(self.phone.wpa_status().get("wpa_state"), "COMPLETED", "a look cost the phone its connection")

        # Back on another channel, which the card can only join without the hotspot: that moves along.
        self.wifi_on(11)
        wait_until(lambda: self.channel_now() is None, 200, "the hotspot to step aside")
        self.try_wifi_again()
        wait_until(
            lambda: self.on_wifi() and self.channel_now() == 11,
            180,
            "the Wi-Fi and the hotspot to be back on the new channel",
            poll=2,
        )
        self.phone.leave()
        self.phone.join()
        self.phone_online_by_wifi(self.hotspot())
        self.assertIn(str(FREQUENCY[11]), self.link())

        self.twinfi("stop")
        self.assertTrue(stays_false(lambda: not self.on_wifi(), 5), "the stop dropped the Wi-Fi")
        self.assert_nothing_left()


@runtime
class OwnChannelTest(WifiCase):
    """A card that can be on two channels: the hotspot has one of its own, with hostapd or Wi-Fi Direct."""

    channels = 2

    def test_hostapd_on_a_channel_of_its_own(self) -> None:
        self.configure(channel="1")
        hotspot = self.start_as_it_likes("--method", "hostapd")
        self.assertEqual(hotspot["channel"], 1)
        self.phone.join()
        self.phone_online_by_wifi(hotspot)
        self.assertIn(str(FREQUENCY[6]), self.link())
        self.stop_and_check()

    def test_wifi_direct(self) -> None:
        self.configure(channel="11")
        hotspot = self.start_as_it_likes("--method", "p2p")
        self.assertEqual((hotspot["method"], hotspot["channel"]), ("p2p", 11))
        self.assertTrue(self.on_wifi(), "the start dropped the Wi-Fi")
        self.phone.join()
        self.phone_online_by_wifi(hotspot)
        mac, url = self.phone.mac, self.lab.url(self.lab.server_v4)
        self.twinfi("clients", "pause", mac)
        self.assertIsNone(self.phone.fetch_or_none(url))
        self.twinfi("clients", "resume", mac)
        self.assertEqual(self.phone.fetch(url), HOME_ADDRESS)
        self.twinfi("clients", "disconnect", mac, "--block")
        wait_until(lambda: self.phone.fetch_or_none(url) is None, 15, "the blocked phone to be cut off")
        self.stop_and_check()
        self.assertTrue(self.on_wifi(), "the stop dropped the Wi-Fi")
        groups = [line for line in run(["iw", "dev"]).stdout.splitlines() if "P2P-GO" in line]
        self.assertEqual(groups, [])


@runtime
class FiveGhzTest(RuntimeCase):
    """band=a: a hotspot on 5 GHz, wide and at the most compatible width."""

    def setUp(self) -> None:
        super().setUp()
        run(["iw", "reg", "reload"], check=False)  # the kernel looks for wireless-regdb's file once, at boot
        before = run(["iw", "reg", "get"]).stdout.partition("country ")[2][:2]
        run(["iw", "reg", "set", "US"])
        self.addCleanup(run, ["iw", "reg", "set", before or "00"], check=False)
        wait_until(lambda: "country US" in run(["iw", "reg", "get"]).stdout, 10, "the regulatory domain")

    def test_a_phone_joins_on_5_ghz(self) -> None:
        for width, expected in (("20", 20), ("wide", 80)):
            with self.subTest(width=width):
                self.configure(band="a", channel="36", width=width)
                hotspot = self.start()
                self.assertEqual((hotspot["band"], hotspot["channel"], hotspot["width"]), ("a", 36, expected))
                self.online(self.phone, hotspot)
                self.stop_and_check()
                self.phone.leave()


class NetworkManagerCase(RuntimeCase):
    """NetworkManager runs, and has the card."""

    needs: Sequence[str] = ("nmcli",)

    def manage(self) -> None:
        self.service("NetworkManager")
        wait_until(lambda: self.nmcli("general") is not None, 30, "NetworkManager")
        self.addCleanup(self.nmcli, "device", "set", self.lab.ap_if, "managed", "no")
        self.nmcli("device", "set", self.lab.ap_if, "managed", "yes")
        wait_until(lambda: "disconnected" in self.states().get(self.lab.ap_if, ""), 30, "it to manage the card")

    def nmcli(self, *args: str) -> Optional[str]:
        done = run(["nmcli", "-t", *args], check=False)
        return done.stdout if done.returncode == 0 else None

    def states(self) -> Dict[str, str]:
        rows = (self.nmcli("-f", "DEVICE,STATE", "device") or "").splitlines()
        return dict(row.split(":", 1) for row in rows if ":" in row)


class ManagedWifiCase(NetworkManagerCase, WifiCase):
    def join_by_networkmanager(self) -> None:
        self.manage()
        self.addCleanup(self.nmcli, "connection", "delete", "id", HOME)
        security = ("wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", HOME_PASSWORD)
        address = ("ipv4.method", "manual", "ipv4.addresses", self.own_address, "ipv6.method", "ignore")
        of_its_own = ("type", "wifi", "ifname", self.lab.ap_if, "con-name", HOME, "ssid", HOME)
        # Only in memory: Ubuntu saves it with netplan, which then has NetworkManager take over the wired card too.
        self.assertIsNotNone(self.nmcli("connection", "add", "save", "no", *of_its_own, *security, *address))
        wait_until(self.on_wifi, 90, "NetworkManager to join the Wi-Fi")


@runtime
class ManagedWifiTest(ManagedWifiCase):
    """The Wi-Fi is NetworkManager's, as on most computers; the card is on one channel at a time."""

    def join_wifi(self) -> None:
        self.join_by_networkmanager()

    def test_the_hotspot_makes_room_once_the_wifi_is_back(self) -> None:
        hotspot = self.start_as_it_likes()
        self.assertEqual((hotspot["method"], hotspot["channel"]), ("hostapd", 6))
        self.wifi_on(11)
        wait_until(
            lambda: self.on_wifi() and self.channel_now() == 11,
            300,
            "the Wi-Fi and the hotspot to be back on the new channel",
            poll=2,
        )
        self.stop_and_check()

    def test_what_networkmanager_says(self) -> None:
        """Which networks it joins by itself, and whether the user disconnected the Wi-Fi."""
        card = self.lab.ap_if
        self.assertEqual(list(nm.joins_by_itself(card) or []), [HOME])
        for off, on in (
            (("device", "disconnect", card), ("device", "connect", card)),
            (("connection", "down", "id", HOME), ("connection", "up", "id", HOME)),
        ):
            with self.subTest(off=off):
                self.assertIsNotNone(self.nmcli(*off))
                wait_until(lambda: not self.on_wifi(), 20, "the Wi-Fi to go")
                self.assertEqual(nm.joins_by_itself(card), {})
                self.assertIsNotNone(self.nmcli(*on))
                self.assertTrue(nm.joins_by_itself(card))
        self.stop_wifi()
        wait_until(lambda: not self.on_wifi(), 30, "the Wi-Fi to be lost")
        self.assertTrue(stays_false(lambda: not nm.joins_by_itself(card), 30), "it gave the lost Wi-Fi up")


@runtime
class IwdTest(ManagedWifiCase):
    """The Wi-Fi is iwd's instead of wpa_supplicant's: by itself, and as NetworkManager's."""

    needs = ("nmcli", "iwctl")

    def setUp(self) -> None:
        self.password = Path("/var/lib/iwd", f"{HOME}.psk")
        self.addCleanup(self.password.unlink, missing_ok=True)
        super().setUp()

    def join_wifi(self) -> None:
        """Nothing yet: each test has its own way."""

    def share(self) -> None:
        """The hotspot starts next to the Wi-Fi, a phone gets online by both, and the stop leaves the Wi-Fi."""
        hotspot = self.start_as_it_likes()
        self.assertEqual((hotspot["method"], hotspot["channel"]), ("hostapd", 6))
        self.assertTrue(self.on_wifi(), "the start dropped the Wi-Fi")
        self.phone.join()
        self.phone_online_by_wifi(hotspot)
        self.assertTrue(stays_false(lambda: not self.status()["active"], 20), "iwd ended the hotspot")
        self.twinfi("stop")
        self.assertTrue(stays_false(lambda: not self.on_wifi(), 5), "the stop dropped the Wi-Fi")
        self.assert_nothing_left()

    def iwctl_joins(self) -> bool:
        """As a person does. It fails until iwd has the card and has seen the network."""
        station = ("station", self.lab.ap_if)
        run(["iwctl", *station, "scan"], check=False)
        joined = run(["iwctl", "--passphrase", HOME_PASSWORD, *station, "connect", HOME], check=False)
        return joined.returncode == 0

    def test_iwd_by_itself(self) -> None:
        self.service("iwd")
        wait_until(self.iwctl_joins, 60, "iwd to join the Wi-Fi", poll=2)
        wait_until(self.on_wifi, 10, "the card to be on the Wi-Fi")
        run(["ip", "addr", "replace", self.own_address, "dev", self.lab.ap_if])
        self.internet_by_wifi()
        self.share()

    def test_iwd_for_networkmanager(self) -> None:
        setting = Path("/etc/NetworkManager/conf.d/91-twinfi-runtime.conf")
        # It reads that only when it starts: off before the file comes, and after it is gone as it was before.
        self.service("NetworkManager", on=False)
        self.addCleanup(run, ["systemctl", "stop", "NetworkManager"], check=False)
        self.addCleanup(setting.unlink)
        setting.write_text("[device]\nwifi.backend=iwd\n", encoding="utf-8")
        self.service("iwd")
        self.join_by_networkmanager()
        shown = ["ip", "-o", "addr", "show", "dev", self.lab.ap_if]
        wait_until(lambda: self.own_address in run(shown).stdout, 30, "NetworkManager to give the card its address")
        self.internet_by_wifi()
        self.share()


@runtime
class NetworkManagerTest(NetworkManagerCase):
    """NetworkManager's own hotspot, on an interface of its own and on the card itself."""

    def setUp(self) -> None:
        super().setUp()
        self.manage()

    def test_on_an_interface_of_its_own(self) -> None:
        self.used("nmcli")

    def test_on_the_card_itself(self) -> None:
        self.used("nmcli-single", "--allow-disconnect")

    def join_between_scans(self, phone: Phone) -> None:
        """NetworkManager looks for networks with the card at first, which silences it for up to 10 seconds. A
        phone that got no answer then ignores the hotspot for up to 2 minutes, unless its user taps on it again."""
        for _ in range(4):
            try:
                phone.join(timeout=30)
                return
            except AssertionError:
                phone.leave()
        phone.join(timeout=30)

    def used(self, method: str, *options: str) -> None:
        document = json_document(self.twinfi("start", "--method", method, *options, "--json").stdout)
        hotspot = cast(StartJson, document)["hotspot"]
        self.assertEqual((hotspot["method"], hotspot["ssid"]), (method, SSID))
        phone = self.phone
        self.join_between_scans(phone)
        lease = phone.dhcp()
        url = self.lab.url(self.lab.server_v4)
        wait_until(lambda: phone.fetch_or_none(url) == self.lab.up_v4, 60, "the phone to reach the internet")
        self.assertEqual(self.client(phone.mac)["ip"], lease.ip)
        self.twinfi("clients", "pause", phone.mac)
        self.assertIsNone(phone.fetch_or_none(url))
        self.twinfi("clients", "resume", phone.mac)
        self.assertEqual(phone.fetch(url), self.lab.up_v4)
        self.stop_and_check()
        self.assertNotIn("twinfi", self.nmcli("-f", "NAME", "connection", "show") or "")
        self.assertEqual(list(Path("/run/NetworkManager/system-connections").glob("twinfi*")), [])
