"""The real hotspot on virtual WiFi radios (mac80211_hwsim): phones join, get addresses and reach
a fake internet through it, and stop leaves the computer as it was.

Needs root, the lab of setup.sh, and TWINFI_RUNTIME=1; skipped everywhere else
(``make check``, the CI test job). See tests/runtime/README.md.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Callable, Dict, List, Optional, cast

from tests.runtime.lab import (
    ENV_FILE,
    LAB_DIR,
    PASSWORD,
    RUN_DIR,
    SSID,
    Lab,
    Lease,
    Phone,
    Snapshot,
    active_units,
    ap_interface,
    firewall_rules,
    json_document,
    keep_own_settings,
    restore_own_settings,
    run,
    scrub,
    stays_false,
    twinfi_binary,
    twinfi_processes,
    wait_until,
)
from twinfi_cli.schema import ClientJson, HotspotJson, PersonJson, SlowJson, StartJson, Status, conforms

RUNTIME = os.environ.get("TWINFI_RUNTIME") == "1"
SKIP_REASON = "runtime tests: set TWINFI_RUNTIME=1 and run as root in the lab of tests/runtime/setup.sh"

KBPS = 1000  # the speed limit tested: 125 kB/s


def setUpModule() -> None:
    if not RUNTIME:
        return
    # Asked for, so a lab that isn't there is an error, not a skip.
    if os.geteuid() != 0:
        raise RuntimeError("TWINFI_RUNTIME=1: the runtime tests need root")
    if not ENV_FILE.exists():
        raise RuntimeError(f"TWINFI_RUNTIME=1 but {ENV_FILE} is missing: run tests/runtime/setup.sh first")
    keep_own_settings()


def tearDownModule() -> None:
    if RUNTIME:
        restore_own_settings()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class LabTest(unittest.TestCase):
    """The lab itself works: a phone joins a plain hostapd on the hotspot's radio (an open network:
    security is twinfi's part). When this fails, the environment is broken, not twinfi.
    """

    def setUp(self) -> None:
        self.lab = Lab.load()
        self.phone = Phone(1, self.lab.phone_ifs[0])
        self.addCleanup(self.phone.leave)
        self.addCleanup(self._stop_hostapd)

    def _stop_hostapd(self) -> None:
        pidfile = LAB_DIR / "lab-hostapd.pid"
        if pidfile.exists():
            run(["kill", pidfile.read_text(encoding="utf-8").strip()], check=False)
            wait_until(lambda: not shutil.which("pgrep") or self._hostapd_gone(), 10, "the lab's hostapd to exit")
            pidfile.unlink(missing_ok=True)  # hostapd removes it as it exits
        run(["ip", "addr", "flush", "dev", self.lab.ap_if], check=False)
        run(["ip", "link", "set", self.lab.ap_if, "down"], check=False)
        run(["iw", "dev", self.lab.ap_if, "set", "type", "managed"], check=False)

    @staticmethod
    def _hostapd_gone() -> bool:
        return run(["pgrep", "-f", str(LAB_DIR / "lab-hostapd.conf")], check=False).returncode != 0

    def test_a_phone_joins_a_plain_hostapd_and_reaches_it(self) -> None:
        conf = LAB_DIR / "lab-hostapd.conf"
        conf.write_text(
            f"interface={self.lab.ap_if}\n"
            "driver=nl80211\n"
            f"ctrl_interface={LAB_DIR / 'lab-hostapd'}\n"
            "ssid=twinfi-lab-check\n"
            "hw_mode=g\n"
            "channel=1\n",
            encoding="utf-8",
        )
        log = LAB_DIR / "lab-hostapd.log"
        run(["hostapd", "-B", "-P", str(LAB_DIR / "lab-hostapd.pid"), "-f", str(log), str(conf)])
        run(["ip", "addr", "add", "10.99.0.1/24", "dev", self.lab.ap_if])

        self.phone.join("twinfi-lab-check", key_mgmt="NONE")
        run(["ip", "-n", self.phone.ns, "addr", "add", "10.99.0.2/24", "dev", self.phone.iface])

        self.assertTrue(self.phone.ping("10.99.0.1"), "the phone can't reach the access point over the air")
        self.assertEqual(self.phone.wpa_status().get("key_mgmt"), "NONE")


def gateway(hotspot: HotspotJson) -> str:
    address = hotspot["gateway"]
    assert address is not None, "a hostapd hotspot has a gateway"
    return address


class RuntimeCase(unittest.TestCase):
    """twinfi on the lab's radio, the phones off, the computer clean; every test leaves it so."""

    settings: Dict[str, str] = {}  # the profile's settings for every test of the class

    def setUp(self) -> None:
        self.lab = Lab.load()
        self.phones = [Phone(n + 1, iface) for n, iface in enumerate(self.lab.phone_ifs)]
        self.phone = self.phones[0]
        self.twinfi_env: Dict[str, str] = {}
        self.assertEqual(firewall_rules(), [], "an earlier test left firewall rules")
        self.before = Snapshot.take()
        self.addCleanup(scrub, self.lab, self.before)
        self.addCleanup(self.twinfi, "stop", check=False)
        for phone in self.phones:
            self.addCleanup(phone.leave)
        self.configure()

    # ── twinfi ────────────────────────────────────────────────────────────────

    def twinfi(self, *args: str, check: bool = True, input: Optional[str] = None) -> subprocess.CompletedProcess[str]:
        return run([twinfi_binary(), *args], check=check, input=input, env=self.twinfi_env, timeout=120)

    def configure(self, **settings: str) -> None:
        """A new profile: the lab's network on the lab's radio, with the class's settings and ``settings``."""
        shutil.rmtree("/etc/twinfi", ignore_errors=True)
        wanted = {"ssid": SSID, "band": "bg", "interface": self.lab.ap_if, **self.settings, **settings}
        self.twinfi("config", *[arg for key, value in wanted.items() for arg in ("--set", f"{key}={value}")])
        self.twinfi("config", "--password-stdin", input=PASSWORD + "\n")

    def start(self) -> HotspotJson:
        document = cast(StartJson, json_document(self.twinfi("start", "--method", "hostapd", "--json").stdout))
        hotspot = document["hotspot"]
        self.assertEqual(document["method"], "hostapd")
        self.assertEqual(hotspot["ap_interface"], ap_interface(self.lab))
        self.assertEqual(hotspot["ssid"], SSID)
        return hotspot

    def status(self) -> Status:
        return cast(Status, json_document(self.twinfi("status", "--json").stdout))

    def clients(self) -> List[ClientJson]:
        return cast(List[ClientJson], json_document(self.twinfi("clients", "--json").stdout))

    def client(self, mac: str) -> ClientJson:
        listed = self.clients()
        found = [c for c in listed if c["mac"] == mac]
        self.assertEqual(len(found), 1, f"twinfi clients doesn't list {mac} once: {listed}")
        return found[0]

    def stop_and_check(self) -> None:
        """``twinfi stop``: nothing of the hotspot is left, and what it changed is as it was."""
        self.twinfi("stop")
        self.assert_nothing_left()

    def assert_nothing_left(self) -> None:
        left = firewall_rules() + [f"{pid}: {cmd}" for pid, cmd in twinfi_processes().items()] + active_units()
        if Path("/sys/class/net", ap_interface(self.lab)).exists():
            left.append(f"interface {ap_interface(self.lab)}")
        addresses = run(["ip", "-o", "addr", "show", "dev", self.lab.ap_if, "scope", "global"]).stdout.strip()
        if addresses:
            left.append(f"addresses on {self.lab.ap_if}: {addresses}")
        left += [i for i in os.listdir("/sys/class/net") if i.endswith("_gu")]
        left += [str(p) for p in RUN_DIR.glob("*") if p.name in ("state.json", "hostapd.psks") or "shared" in p.name]
        left += self.before.differences(Snapshot.take())
        self.assertEqual(left, [], "the hotspot left these behind")
        status = self.status()
        self.assertFalse(status["active"])
        self.assertIsNone(status["hotspot"])

    def hide_iptables(self) -> None:
        """twinfi finds nft but no iptables (or firewalld), as on a system with nftables only."""
        tools = Path(tempfile.mkdtemp(prefix="twinfi-tools-"))
        self.addCleanup(shutil.rmtree, tools, True)
        for directory in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
            for program in sorted(Path(directory).iterdir()) if Path(directory).is_dir() else []:
                hidden = program.name.startswith(("iptables", "ip6tables", "firewall-cmd"))
                link = tools / program.name
                if not hidden and not link.is_symlink():  # a link may dangle: is_symlink, not exists
                    link.symlink_to(program)
        self.twinfi_env["TWINFI_PATH"] = str(tools)
        # Docker's iptables policy drops forwarded traffic, and twinfi's nftables table
        # can't override another table's drop: twinfi says so in a note. Not under test here.
        policy = run(["iptables", "-S", "FORWARD"]).stdout.splitlines()[0].split()[-1]
        if policy != "ACCEPT":
            run(["iptables", "-P", "FORWARD", "ACCEPT"])
            self.addCleanup(run, ["iptables", "-P", "FORWARD", policy])

    # ── phones ────────────────────────────────────────────────────────────────

    def online(self, phone: Phone, hotspot: HotspotJson, key_mgmt: str = "WPA-PSK") -> Lease:
        """``phone`` joins, gets an address from the hotspot and reaches the fake internet through its NAT."""
        phone.join(key_mgmt=key_mgmt)
        return self.addressed(phone, hotspot)

    def addressed(self, phone: Phone, hotspot: HotspotJson) -> Lease:
        """``phone``, joined, gets an address and reaches the fake internet as this computer."""
        lease = phone.dhcp()
        subnet = hotspot["subnet"]
        assert subnet is not None
        self.assertIn(ipaddress.IPv4Address(lease.ip), ipaddress.IPv4Network(subnet))
        self.assertEqual(lease.router, gateway(hotspot))
        self.assertEqual(lease.dns, [gateway(hotspot)], "devices must ask the hotspot for names")
        self.assertTrue(phone.ping(gateway(hotspot)), f"{phone.name} can't ping the hotspot")
        seen = phone.fetch(self.lab.url(self.lab.server_v4))
        self.assertEqual(seen, self.lab.up_v4, "the fake internet must see this computer's address (NAT)")
        return lease


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class HotspotTest(RuntimeCase):
    """A phone joins, gets an address and DNS, reaches the internet through NAT; stop undoes it all."""

    def test_a_phone_reaches_the_internet_through_iptables_nat(self) -> None:
        self.journey()

    def test_a_phone_reaches_the_internet_through_nftables_nat(self) -> None:
        self.hide_iptables()
        hotspot = self.journey()
        self.assertEqual(hotspot["firewall"].get("backend"), "nftables")

    def journey(self) -> HotspotJson:
        hotspot = self.start()
        self.assertEqual(hotspot["band"], "bg")
        lease = self.online(self.phone, hotspot)

        # DNS through the hotspot: dnsmasq answers from this computer's /etc/hosts.
        found = self.phone.lookup(lease.dns[0], self.lab.server_name)
        self.assertEqual(found, [self.lab.server_v4])
        seen = self.phone.fetch(self.lab.url(found[0]))
        self.assertEqual(seen, self.lab.up_v4)
        self.assertNotEqual(seen, lease.ip)

        status = self.status()
        self.assertTrue(status["active"])
        self.assertEqual([c["ip"] for c in status["clients"] if c["mac"] == self.phone.mac], [lease.ip])
        self.assertEqual(self.client(self.phone.mac)["ip"], lease.ip)

        self.stop_and_check()
        self.assertFalse(self.phone.ping(gateway(hotspot), count=1), "the phone still reaches a stopped hotspot")
        return hotspot


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class SecurityTest(RuntimeCase):
    """WPA3 (SAE) next to WPA2 by default; WPA2 only with security=wpa2."""

    def require_sae(self, phone: Phone) -> None:
        if "SAE" not in phone.capability("key_mgmt"):
            self.skipTest("this wpa_supplicant can't do WPA3 (SAE)")

    def test_wpa3_devices_use_sae_and_the_others_wpa2(self) -> None:
        hotspot = self.start()
        self.assertEqual(hotspot["security"], "wpa2/wpa3")
        wpa3, wpa2 = self.phones

        wpa3.start_supplicant(SSID, PASSWORD, key_mgmt="SAE")
        self.require_sae(wpa3)
        wpa3.wait_connected()
        self.assertEqual(wpa3.wpa_status().get("key_mgmt"), "SAE")
        self.addressed(wpa3, hotspot)

        self.online(wpa2, hotspot)
        self.assertEqual(wpa2.wpa_status().get("key_mgmt"), "WPA2-PSK")
        self.stop_and_check()

    def test_security_wpa2_turns_wpa3_only_devices_away(self) -> None:
        self.configure(security="wpa2")
        hotspot = self.start()
        self.assertEqual(hotspot["security"], "wpa2")
        wpa3, wpa2 = self.phones

        wpa3.start_supplicant(SSID, PASSWORD, key_mgmt="SAE")
        self.require_sae(wpa3)
        self.online(wpa2, hotspot)
        self.assertEqual(wpa2.wpa_status().get("key_mgmt"), "WPA2-PSK")
        self.assertTrue(stays_false(wpa3.connected, 15), "a WPA3-only phone joined a WPA2-only hotspot")
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class BlockTest(RuntimeCase):
    """A blocked device is dropped and can't rejoin, also after a restart, until it is unblocked."""

    def test_a_blocked_phone_stays_out_until_unblocked(self) -> None:
        hotspot = self.start()
        self.online(self.phone, hotspot)
        mac = self.phone.mac

        self.twinfi("clients", "disconnect", mac, "--block")
        wait_until(lambda: not self.phone.connected(), 15, "the blocked phone to be dropped")
        self.assertTrue(stays_false(self.phone.connected, 15), "the blocked phone joined again")
        status = self.status()
        hotspot_now = status["hotspot"]
        assert hotspot_now is not None
        self.assertIn(mac, hotspot_now["blocked"])
        self.assertIn(mac, status["config"]["blocked_macs"] or [])

        # Turning WiFi off and on doesn't help, nor does a restart of the hotspot.
        self.phone.leave()
        self.phone.start_supplicant(SSID, PASSWORD)
        self.assertTrue(stays_false(self.phone.connected, 15), "the blocked phone joined after trying again")
        self.twinfi("stop")
        hotspot = self.start()
        self.assertTrue(stays_false(self.phone.connected, 15), "the blocked phone joined the restarted hotspot")

        self.twinfi("clients", "unblock", mac)
        self.phone.leave()
        self.online(self.phone, hotspot)
        self.assertFalse(self.client(mac)["blocked"])
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class PauseTest(RuntimeCase):
    """twinfi clients pause takes a device's internet, not its connection; resume gives it back."""

    def test_a_paused_phone_stays_connected_without_internet(self) -> None:
        hotspot = self.start()
        lease = self.online(self.phone, hotspot)
        mac, url = self.phone.mac, self.lab.url(self.lab.server_v4)
        self.twinfi("clients", "limit", mac, "4000")
        self.twinfi("clients", "limit", mac, "8000")  # a limit's filters must not let it through
        self.twinfi("clients", "pause", mac)
        self.assertTrue(self.client(mac)["paused"])
        self.assertNotEqual(self.phone.curl(url, max_time=4).returncode, 0, "a paused phone reached the internet")
        self.assertFalse(self.phone.ping(lease.router))
        # It can join again and get an address, so it doesn't look for another network.
        self.phone.leave()
        self.phone.join()
        self.assertEqual(self.phone.dhcp().ip, lease.ip)
        self.assertNotEqual(self.phone.curl(url, max_time=4).returncode, 0, "it got through by joining again")

        self.twinfi("clients", "resume", mac)
        self.assertEqual(self.phone.fetch(url), self.lab.up_v4)
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class LiveSettingsTest(RuntimeCase):
    """Settings a running hotspot takes on without a restart."""

    def test_a_new_password_and_name_while_running(self) -> None:
        new = "another-password"
        hotspot = self.start()
        lease = self.online(self.phone, hotspot)
        self.twinfi("config", "--password-stdin", input=new + "\n")
        self.assertTrue(stays_false(self.phone.connected, 10), "the phone is back with the old password")
        self.phone.leave()
        self.phone.join(password=new)
        self.assertEqual(self.addressed(self.phone, hotspot).ip, lease.ip)

        name = "twinfi-renamed"
        out = self.twinfi("config", "--set", f"ssid={name}", "--set", "security=wpa2", "--set", "metered=yes").stdout
        self.assertNotIn("Restart", out)
        self.phone.leave()
        self.phone.join(name, password=new)
        self.addressed(self.phone, hotspot)
        now = self.status()["hotspot"]
        assert now is not None
        self.assertEqual((now["ssid"], now["security"], now["metered"]), (name, "wpa2", True))
        self.assertEqual(now["started_at"], hotspot["started_at"])
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class PeopleTest(RuntimeCase):
    """People's own passwords: added while the hotspot runs, and taken away without troubling the others."""

    def person(self, name: str) -> str:
        added = json_document(self.twinfi("people", "add", name, "--json").stdout)
        return cast(PersonJson, added)["join"]["password"]

    def test_a_password_taken_away_disconnects_only_its_devices(self) -> None:
        ana, other = self.phones
        anas = self.person("Ana")  # before the start: with someone there, it offers WPA2 only
        hotspot = self.start()
        self.assertEqual(hotspot["security"], "wpa2")
        self.online(other, hotspot)  # with the hotspot's password
        bos = self.person("Bo")
        self.assertTrue(other.connected(), "adding a password disconnected a phone")
        ana.join(password=bos)
        ana.leave()
        ana.join(password=anas)
        self.addressed(ana, hotspot)

        self.twinfi("people", "remove", "Ana")
        wait_until(lambda: not ana.connected(), 15, "Ana's phone to be disconnected")
        self.assertTrue(stays_false(ana.connected, 10), "Ana's phone joined with a password that was taken away")
        self.assertTrue(other.connected(), "taking Ana's password away disconnected another phone")
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class GuestNetworkTest(RuntimeCase):
    """twinfi guest: a network that reaches the internet and nothing else, and comes and goes by itself."""

    def test_guests_reach_only_the_internet_with_iptables(self) -> None:
        self.visit()

    def test_guests_reach_only_the_internet_with_nftables(self) -> None:
        self.hide_iptables()
        self.visit()

    def visit(self) -> None:
        own, visitor = self.phones
        hotspot = self.start()
        lease = self.online(own, hotspot)
        join = cast(PersonJson, json_document(self.twinfi("guest", "on", "Visitors", "--json").stdout))["join"]
        self.assertTrue(own.connected(), "the guest network disconnected a device of the hotspot's own")
        running = self.status()["hotspot"]
        assert running is not None and running["guest"] is not None, running
        guest = running["guest"]

        visitor.join("Visitors", password=join["password"])
        address = visitor.dhcp()
        self.assertIn(ipaddress.IPv4Address(address.ip), ipaddress.IPv4Network(guest["subnet"]))
        self.assertEqual(address.dns, [guest["gateway"]])
        self.assertEqual(visitor.lookup(address.dns[0], "localhost.invalid"), [])
        self.assertEqual(visitor.fetch(self.lab.url(self.lab.server_v4)), self.lab.up_v4)
        self.assertTrue(self.client(visitor.mac)["guest"])
        self.assertFalse(self.client(own.mac)["guest"])

        # This computer, by each of its addresses, what is next to it, and the other devices.
        run(["ip", "-n", own.ns, "link", "set", "lo", "up"], check=False)
        server = subprocess.Popen(
            [sys.executable, "-m", "http.server", "--bind", "::", "8099"], stdout=subprocess.DEVNULL
        )
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        wait_until(lambda: own.curl(f"http://{gateway(hotspot)}:8099/", max_time=2).returncode == 0, 10, "the server")
        for there in (gateway(hotspot), guest["gateway"], self.lab.up_v4):
            self.assertNotEqual(visitor.curl(f"http://{there}:8099/", max_time=3).returncode, 0, there)
        far = self.lab.up_v4.rsplit(".", 1)[0] + ".2"
        self.assertTrue(own.ping(far))
        for there in (far, lease.ip, gateway(hotspot)):
            self.assertFalse(visitor.ping(there, count=1), f"a guest reached {there}")
        self.assertFalse(own.ping(address.ip, count=1), "the hotspot's own devices reach a guest")
        self.check_ipv6(own, visitor, hotspot["ap_interface"], guest["interface"])

        self.twinfi("clients", "limit", visitor.mac, "4000")
        self.twinfi("clients", "pause", visitor.mac)
        url = self.lab.url(self.lab.server_v4)
        self.assertNotEqual(visitor.curl(url, max_time=4).returncode, 0, "a paused guest reached the internet")
        self.twinfi("clients", "resume", visitor.mac)
        self.assertEqual(visitor.fetch(url), self.lab.up_v4)

        self.twinfi("clients", "disconnect", visitor.mac, "--block")
        wait_until(lambda: not visitor.connected(), 15, "the blocked guest to be dropped")
        self.assertTrue(stays_false(visitor.connected, 8), "the blocked guest joined again")
        self.twinfi("guest", "off")
        self.assertTrue(own.connected(), "turning the guest network off disconnected a device of the hotspot's own")
        self.assertEqual(own.fetch(url), self.lab.up_v4)
        self.twinfi("guest", "on")
        self.stop_and_check()

    def check_ipv6(self, own: Phone, visitor: Phone, ap: str, guest_ap: str) -> None:
        """Guests don't reach this computer by IPv6, even once another program turned it on."""
        own_url = f"http://[{self.link_local(ap)}%{own.iface}]:8099/"
        wait_until(lambda: own.curl(own_url, max_time=2).returncode == 0, 10, "the server by IPv6")
        # As systemd-networkd does, where it is set to configure every interface.
        Path("/proc/sys/net/ipv6/conf", guest_ap, "disable_ipv6").write_text("0\n")
        url = f"http://[{self.link_local(guest_ap)}%{visitor.iface}]:8099/"
        self.assertTrue(stays_false(lambda: visitor.curl(url, max_time=2).returncode == 0, 6), "a guest got in by IPv6")

    def link_local(self, name: str) -> str:
        """The link-local IPv6 address of an interface of this computer, once it can be used."""

        def usable() -> List[str]:
            out = run(["ip", "-6", "-o", "addr", "show", "dev", name, "scope", "link", "-tentative"]).stdout
            return re.findall(r"inet6 ([^/\s]+)", out)

        wait_until(lambda: bool(usable()), 10, f"an IPv6 address on {name}")
        return usable()[0]


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class IsolationTest(RuntimeCase):
    """isolate=yes: devices reach the internet but not each other (which they do without it)."""

    def two_phones_online(self) -> List[Lease]:
        hotspot = self.start()
        return [self.online(phone, hotspot) for phone in self.phones]

    def test_isolated_devices_reach_the_internet_but_not_each_other(self) -> None:
        _, second = self.two_phones_online()
        self.assertTrue(self.phone.ping(second.ip), "without isolate, devices reach each other")
        self.stop_and_check()
        for phone in self.phones:
            phone.leave()

        self.configure(isolate="yes")
        _, second = self.two_phones_online()
        self.assertFalse(self.phone.ping(second.ip), "with isolate=yes, a device reached another")
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class Ipv6Test(RuntimeCase):
    """ipv6=yes: a unique local address by SLAAC and the IPv6 internet through NAT66; stop puts it all back."""

    settings = {"ipv6": "yes"}

    def test_a_phone_reaches_the_ipv6_internet_through_nat66(self) -> None:
        up = self.lab.up_if
        hotspot = self.start()
        prefix = hotspot["ipv6"].get("prefix")
        self.assertIsNotNone(prefix, f"no IPv6 for devices: {hotspot['notes']}")
        assert prefix is not None
        network = ipaddress.IPv6Network(prefix)
        self.assertTrue(network.subnet_of(ipaddress.IPv6Network("fd00::/8")), network)
        # Forwarding is on, and the uplink keeps taking router advertisements.
        self.assertEqual(Snapshot.take().forwarding["all"], "1")
        if self.before.accept_ra.get(up) == "1":
            self.assertEqual(Snapshot.take().accept_ra[up], "2")

        self.online(self.phone, hotspot)
        wait_until(
            lambda: any(a in network for a in self.phone.ipv6_addresses()), 30, "an address in the hotspot's prefix"
        )
        v6_gateway = hotspot["ipv6"].get("gateway")
        assert v6_gateway is not None
        self.assertEqual(self.phone.lookup(v6_gateway, self.lab.server_name, "AAAA"), [self.lab.server_v6])
        seen = self.phone.fetch(self.lab.url(self.lab.server_v6))
        self.assertEqual(seen, self.lab.up_v6, "the IPv6 internet must see this computer's address (NAT66)")

        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class CrashTest(RuntimeCase):
    """A start killed part-way: the next start works, and its stop leaves nothing behind."""

    settings = {"ipv6": "yes"}

    def test_a_start_killed_once_hostapd_runs(self) -> None:
        self.killed_start(self.hostapd_runs, "hostapd to run")

    def test_a_start_killed_while_it_shares_the_connection(self) -> None:
        self.killed_start((RUN_DIR / "ipv6-shared.json").exists, "IPv6 sharing to begin")

    @staticmethod
    def hostapd_runs() -> bool:
        return run(["systemctl", "is-active", "--quiet", "twinfi-hostapd.service"], check=False).returncode == 0

    def killed_start(self, ready: Callable[[], bool], what: str) -> None:
        start = subprocess.Popen(
            [twinfi_binary(), "start", "--method", "hostapd"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            wait_until(lambda: ready() or start.poll() is not None, 60, what, poll=0.02)
        finally:
            start.kill()
            start.wait()
        self.assertEqual(start.returncode, -9, f"the start ended before {what}")
        self.assertFalse((RUN_DIR / "state.json").exists(), f"the start had finished at {what}")

        hotspot = self.start()
        self.online(self.phone, hotspot)
        self.stop_and_check()


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class SpeedLimitTest(RuntimeCase):
    """twinfi clients limit slows a device's downloads; unlimit lets it go."""

    def test_a_limited_phone_downloads_slower(self) -> None:
        hotspot = self.start()
        self.online(self.phone, hotspot)
        mac = self.phone.mac
        big, small = (
            self.lab.url(self.lab.server_v4, "/blob/8000000"),
            self.lab.url(self.lab.server_v4, "/blob/1000000"),
        )

        free = self.phone.download_speed(big)
        self.twinfi("clients", "limit", mac, str(KBPS))
        self.assertEqual(self.client(mac)["limit_kbps"], KBPS)
        limited = self.phone.download_speed(small)
        self.twinfi("clients", "unlimit", mac)
        again = self.phone.download_speed(big)

        speeds = f"free {free / 1000:.0f} kB/s, limited {limited / 1000:.0f} kB/s, unlimited {again / 1000:.0f} kB/s"
        print(f"\n{self.id()}: {speeds}", file=sys.stderr)  # how far from the thresholds, in CI's log
        self.assertLess(limited, 2 * KBPS * 1000 / 8, speeds)
        self.assertGreater(free, 4 * limited, speeds)
        self.assertGreater(again, 4 * limited, speeds)
        self.stop_and_check()

    def test_the_speed_to_a_phone_is_measured(self) -> None:
        """twinfi why-slow --speed: from the radio's own count, with nothing on the phone."""
        hotspot = self.start()
        self.online(self.phone, hotspot)
        mac = self.phone.mac

        def measured() -> float:
            document = json_document(self.twinfi("why-slow", "--speed", "--json").stdout)
            assert conforms(document, SlowJson) and document["speed"] is not None, document
            self.assertIsNotNone(document["speed"]["problem"], "the lab has no internet")
            self.assertIn(mac, document["speed"]["devices"], self.status()["clients"])
            return document["speed"]["devices"][mac]

        free = measured()
        self.twinfi("clients", "limit", mac, str(KBPS))
        limited = measured()
        print(f"\n{self.id()}: free {free} Mbit/s, limited {limited} Mbit/s", file=sys.stderr)
        self.assertLess(limited, 3 * KBPS / 1000)
        self.assertGreater(free, 2 * limited)
        self.stop_and_check()
