"""What the hotspot's owner decides about its devices, on virtual radios: sites, groups, data caps, times
without internet, passes, who may join and ports that lead to a device."""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timedelta
from typing import List

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import (
    PASSWORD,
    SSID,
    Phone,
    ap_interface,
    inet,
    json_document,
    run,
    stays_false,
    twinfi_processes,
    wait_until,
)
from twinfi_cli.schema import HotspotJson, UsageDays, conforms

MB = 1_000_000
WATCHED = 90  # seconds within which the watcher must have acted: it looks every 15 to 30

setUpModule = set_up
tearDownModule = tear_down

# Answers what it gets, with its own name in front: on a phone, for a forwarded UDP port.
UDP_ECHO = """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("0.0.0.0", int(sys.argv[1])))
while True:
    data, sender = s.recvfrom(100)
    s.sendto(b"phone:" + data, sender)
"""
UDP_ASK = """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2)
s.sendto(b"hello", (sys.argv[1], int(sys.argv[2])))
print(s.recv(100).decode())
"""


class DeviceCase(RuntimeCase):
    """Phones online, and whether they have internet."""

    def url(self, path: str = "/ip") -> str:
        return self.lab.url(self.lab.server_v4, path)

    def has_internet(self, phone: Phone) -> bool:
        return phone.curl(self.url(), max_time=4).returncode == 0

    def both_online(self) -> HotspotJson:
        hotspot = self.start()
        for phone in self.phones:
            self.online(phone, hotspot)
        return hotspot

    def keep_busy(self, phone: Phone) -> None:
        """Have ``phone`` use the internet, a little at a time, until the test ends."""
        done = threading.Event()

        def download() -> None:
            while not done.is_set():
                phone.curl(self.url("/blob/200000"), max_time=4)
                done.wait(1)

        thread = threading.Thread(target=download)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(done.set)


@runtime
class SitesTest(DeviceCase):
    """twinfi sites: by name, also for a device that asks another DNS server or an encrypted one."""

    def test_sites_with_iptables(self) -> None:
        self.sites()

    def test_sites_with_nftables(self) -> None:
        self.hide_iptables()
        self.sites()

    def sites(self) -> None:
        hotspot = self.both_online()
        blocked, free = self.phones
        name, here = self.lab.inner_name, str(hotspot["gateway"])
        self.assertEqual(blocked.lookup(here, name), [self.lab.server_v4])
        encrypted = f"http://{self.lab.server_v4}:853/ip"
        self.assertEqual(blocked.fetch(encrypted), self.lab.up_v4)

        self.twinfi("sites", "block", name, "--device", blocked.mac)
        for server in (here, self.lab.dns_v4):
            self.assertNotIn(self.lab.server_v4, blocked.lookup(server, name), f"asking {server}")
            self.assertEqual(free.lookup(server, name), [self.lab.server_v4], "it is blocked for the other device only")
        self.assertNotEqual(blocked.curl(encrypted, max_time=4).returncode, 0, "encrypted DNS gets around it")

        self.twinfi("sites", "block", name)
        self.assertNotIn(self.lab.server_v4, free.lookup(here, name), "it is blocked for everyone")
        self.twinfi("sites", "unblock", name)
        self.twinfi("sites", "unblock", name, "--device", blocked.mac)
        for phone in self.phones:
            self.assertEqual(phone.lookup(here, name), [self.lab.server_v4])
        self.assertEqual(blocked.fetch(encrypted), self.lab.up_v4)
        self.twinfi("sites", "block", name, "--device", blocked.mac)
        self.stop_and_check()


@runtime
class GroupsTest(DeviceCase):
    """twinfi groups: what is set for a group holds for its devices and no other."""

    def test_a_group_is_paused_and_kept_from_a_site(self) -> None:
        hotspot = self.both_online()
        kid, other = self.phones
        here, name = str(hotspot["gateway"]), self.lab.inner_name
        self.twinfi("clients", "name", kid.mac, "Mia's phone")
        self.twinfi("groups", "add", "Kids", "Mia's phone")
        self.assertEqual(self.client(kid.mac)["name"], "Mia's phone")

        self.twinfi("groups", "pause", "Kids")
        self.assertFalse(self.has_internet(kid))
        self.assertTrue(self.has_internet(other))
        self.twinfi("groups", "resume", "Kids")
        self.assertTrue(self.has_internet(kid))

        self.twinfi("groups", "block", "Kids", name)
        self.assertNotIn(self.lab.server_v4, kid.lookup(here, name))
        self.assertEqual(other.lookup(here, name), [self.lab.server_v4])
        self.twinfi("groups", "remove", "Kids")
        self.assertEqual(kid.lookup(here, name), [self.lab.server_v4])
        self.stop_and_check()


@runtime
class DataCapTest(DeviceCase):
    """A device past its data cap is slowed; past the cap for all, the hotspot can stop. The usage is kept."""

    def test_a_device_past_its_cap_is_slowed_until_it_is_raised(self) -> None:
        self.both_online()
        heavy, light = self.phones
        self.twinfi("clients", "cap", heavy.mac, "3MB")
        heavy.download_speed(self.url(f"/blob/{5 * MB}"))
        wait_until(lambda: self.client(heavy.mac)["capped"], WATCHED, "the watcher to slow the device")
        self.assertFalse(self.client(light.mac)["capped"])
        slowed = heavy.download_speed(self.url("/blob/200000"))
        self.twinfi("clients", "cap", heavy.mac, "1GB")
        wait_until(lambda: not self.client(heavy.mac)["capped"], WATCHED, "the raised cap to let it go")
        again = heavy.download_speed(self.url(f"/blob/{2 * MB}"))
        print(f"\n{self.id()}: slowed {slowed / 1000:.0f} kB/s, then {again / 1000:.0f} kB/s", file=sys.stderr)
        self.assertLess(slowed, 2 * 256_000 / 8)
        self.assertGreater(again, 4 * slowed)

        self.assertGreaterEqual(self.client(heavy.mac)["used_bytes"] or 0, 5 * MB)
        self.stop_and_check()
        used = json_document(self.twinfi("usage", "--json").stdout)
        assert conforms(used, UsageDays), used
        self.assertGreaterEqual(sum(day.get(heavy.mac, 0) for day in used.values()), 5 * MB, "kept after the stop")

    def test_past_the_cap_for_all_devices_the_hotspot_stops(self) -> None:
        self.configure(total_cap="3MB", total_cap_action="stop")
        self.online(self.phone, self.start())
        self.phone.curl(self.url(f"/blob/{5 * MB}"), max_time=60)
        wait_until(lambda: not self.status()["active"], WATCHED, "the hotspot to stop")
        wait_until(lambda: not twinfi_processes(), 15, "its programs to end")
        self.assert_nothing_left()


@runtime
class TimesTest(DeviceCase):
    """Downtime, screen time and guest passes, which the watcher begins and ends."""

    def test_downtime_begins_and_ends(self) -> None:
        self.both_online()
        phone, other = self.phones
        now = datetime.now()
        window = f"{now - timedelta(minutes=2):%H:%M}-{now + timedelta(hours=2):%H:%M}"
        self.twinfi("clients", "downtime", phone.mac, window)
        wait_until(lambda: not self.has_internet(phone), WATCHED, "the downtime to begin")
        self.assertTrue(phone.connected())
        self.assertTrue(self.client(phone.mac)["paused"])
        self.assertTrue(self.has_internet(other))
        self.twinfi("clients", "downtime", phone.mac, "off")
        wait_until(lambda: self.has_internet(phone), WATCHED, "the downtime to end")
        self.stop_and_check()

    def test_screen_time_is_used_up(self) -> None:
        self.both_online()
        phone, other = self.phones
        self.twinfi("clients", "screentime", phone.mac, "1m")
        self.keep_busy(phone)
        wait_until(lambda: self.client(phone.mac)["paused"], 60 + 2 * WATCHED, "a minute of screen time to be used")
        self.assertGreaterEqual(self.client(phone.mac)["screen_time_seconds"] or 0, 60)
        self.assertFalse(self.has_internet(phone))
        self.assertTrue(self.has_internet(other))
        self.twinfi("clients", "screentime", phone.mac, "off")
        wait_until(lambda: self.has_internet(phone), WATCHED, "its internet back")
        self.stop_and_check()

    def test_a_guest_pass_ends(self) -> None:
        self.online(self.phone, self.start())
        began = time.monotonic()
        self.twinfi("clients", "guest", self.phone.mac, "1m")
        wait_until(lambda: not self.phone.connected(), 60 + WATCHED, "the pass to end")
        self.assertGreater(time.monotonic() - began, 50, "the pass ended early")
        self.assertTrue(stays_false(self.phone.connected, 10), "the guest joined again")
        self.stop_and_check()


@runtime
class WhoMayJoinTest(DeviceCase):
    """The allowlist, and a hotspot that doesn't say its name."""

    def test_only_listed_devices_join(self) -> None:
        listed, stranger = self.phones
        self.configure(allowed_macs=listed.mac)
        hotspot = self.start()
        self.online(listed, hotspot)
        stranger.start_supplicant(SSID, PASSWORD)
        self.assertTrue(stays_false(stranger.connected, 15), "a device that isn't listed joined")
        self.twinfi("config", "--set", "allowed_macs=")  # taken on at once
        stranger.wait_connected()
        self.addressed(stranger, hotspot)
        self.stop_and_check()

    def test_a_hidden_hotspot_is_joined_by_name_only(self) -> None:
        self.configure(hidden="yes")
        hotspot = self.start()
        joins, looks = self.phones
        self.assertNotIn(SSID, self.names_seen(looks))
        self.online(joins, hotspot)
        self.twinfi("config", "--set", "hidden=no")
        wait_until(lambda: SSID in self.names_seen(looks), 30, "the hotspot to show its name")
        self.stop_and_check()

    def names_seen(self, phone: Phone) -> List[str]:
        """The networks ``phone`` finds, without asking for one by name."""
        found = ""

        def scanned() -> bool:  # one scan can miss it, or be refused while another runs
            nonlocal found
            found = phone.sh("iw", "dev", phone.iface, "scan", check=False).stdout
            return self.ap_address() in found

        wait_until(scanned, 30, "a scan to find the hotspot", poll=2)
        return [line.partition("SSID:")[2].strip() for line in found.splitlines() if "SSID:" in line]

    def ap_address(self) -> str:
        return run(["cat", f"/sys/class/net/{ap_interface(self.lab)}/address"]).stdout.strip()


@runtime
class ForwardsTest(DeviceCase):
    """A port of this computer leads to a device, for those on the network this computer is on."""

    def test_ports_lead_to_a_device_with_iptables(self) -> None:
        self.forwards()

    def test_ports_lead_to_a_device_with_nftables(self) -> None:
        self.hide_iptables()
        self.forwards()

    def web(self) -> bool:
        return inet("curl", "-sf", "--max-time", "3", f"http://{self.lab.up_v4}:8088/", check=False).returncode == 0

    def udp(self) -> str:
        asked = inet(sys.executable, "-c", UDP_ASK, self.lab.up_v4, "5060", check=False)
        return asked.stdout.strip()

    def forwards(self) -> None:
        hotspot = self.start()
        phone = self.phone
        web = (sys.executable, "-m", "http.server", "--directory", "/usr/share", "80")
        udp = (sys.executable, "-c", UDP_ECHO, "5061")
        self.online(phone, hotspot)
        phone.background(*web)
        phone.background(*udp)
        self.assertFalse(self.web())

        self.twinfi("clients", "forward", phone.mac, "8088", "80")
        self.twinfi("clients", "forward", phone.mac, "5060", "5061", "--udp")
        wait_until(self.web, 10, "the TCP port to lead to the phone")
        self.assertEqual(self.udp(), "phone:hello")

        # Its address is fixed now, also after it joins again.
        kept = self.client(phone.mac)["ip"]
        self.twinfi("clients", "unforward", "8088")
        self.assertFalse(self.web())
        self.assertEqual(self.udp(), "phone:hello", "the other port was closed too")
        phone.leave()
        self.assertEqual(self.online(phone, hotspot).ip, kept)
        self.stop_and_check()
        self.assertFalse(self.web())
        self.assertEqual(self.udp(), "")


@runtime
class IdleStopTest(DeviceCase):
    """idle_stop: with nobody on it, the hotspot stops by itself."""

    def test_a_hotspot_nobody_uses_stops(self) -> None:
        self.configure(idle_stop="1")
        self.online(self.phone, self.start())
        self.assertTrue(stays_false(lambda: not self.status()["active"], 75, poll=5), "it stopped with a phone on it")
        self.phone.leave()
        wait_until(lambda: not self.status()["active"], 60 + WATCHED, "the hotspot to stop")
        wait_until(lambda: not twinfi_processes(), 15, "its programs to end")
        self.assert_nothing_left()
