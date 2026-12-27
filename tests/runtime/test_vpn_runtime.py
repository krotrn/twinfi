"""Devices behind a VPN, on virtual radios: a real WireGuard link and OpenVPN server in the fake internet.

The fake internet counts what reaches it by this computer's own connection, so a device that gets past the VPN
is seen even if it gets no answer.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Sequence
from urllib.parse import urlsplit

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import INET, LAB_DIR, Phone, inet, json_document, run, stays_false, twinfi_binary, wait_until
from twinfi_cli.schema import VpnJson, VpnStatus, conforms

WG_SERVER, WG_CLIENT, WG_PORT = "10.66.0.1", "10.66.0.2", 51820
FAR = "198.51.100.2"  # the fake internet's end of the link to this computer
PUBLIC_DNS = "9.9.9.9"  # what twinfi asks through a VPN that names no DNS server
VPN_NAME = "only-there.test"  # what the VPN's DNS server knows and no other
NM_CONF = Path("/etc/NetworkManager/conf.d/91-twinfi-runtime-uplink.conf")
UPLINK = "twinfi-runtime-uplink"
BACK = 60  # seconds within which the watcher sees that a VPN is up again

setUpModule = set_up
tearDownModule = tear_down


def key_pair() -> List[str]:
    private = run(["wg", "genkey"]).stdout.strip()
    return [private, run(["wg", "pubkey"], input=private).stdout.strip()]


class VpnCase(RuntimeCase):
    needs: Sequence[str] = ("wg", "conntrack", "nft")

    def setUp(self) -> None:
        super().setUp()
        self.keys = tempfile.TemporaryDirectory()
        self.addCleanup(self.keys.cleanup)
        self.url = self.lab.url(self.lab.server_v4)
        # Everything that comes by the link itself, not from a tunnel, and isn't for the tunnel's end.
        inet(
            "nft",
            "add table ip leaks; add chain ip leaks arriving { type filter hook prerouting priority -300; };"
            " add set ip leaks seen { type ipv4_addr . inet_proto . inet_service; flags dynamic; size 999; }",
        )
        self.addCleanup(inet, "nft", "delete table ip leaks", check=False)
        seen = "add @seen { ip daddr . meta l4proto . th dport }"
        inet("nft", f'add rule ip leaks arriving iifname "wan" ip daddr != {FAR} {seen}')
        inet("ip", "addr", "replace", f"{PUBLIC_DNS}/32", "dev", "lo")
        self.serve_dns(PUBLIC_DNS)

    def key_file(self, key: str) -> str:
        """A file with ``key`` for wg, which Ubuntu's AppArmor lets read only what is in /etc/wireguard."""
        with tempfile.NamedTemporaryFile("w", dir="/etc/wireguard", encoding="utf-8", delete=False) as file:
            self.addCleanup(Path(file.name).unlink)
            file.write(key)
        return file.name

    def serve_dns(self, address: str) -> None:
        """A DNS server of the VPN's, that knows VPN_NAME."""
        pidfile = LAB_DIR / "vpn-dns.pid"
        answer = f"--address=/{VPN_NAME}/{self.lab.server_v4}"
        inet(
            *("dnsmasq", "--conf-file=/dev/null", "--no-hosts", "--no-resolv", "--user=root", "--bind-interfaces"),
            *(f"--listen-address={address}", f"--pid-file={pidfile}", answer),
        )
        self.addCleanup(run, ["kill", pidfile.read_text(encoding="utf-8").strip()], check=False)

    def leaked(self) -> List[str]:
        """Where packets went that came by this computer's own connection: address, protocol and port."""
        listed = inet("nft", "list set ip leaks seen").stdout
        return re.findall(r"[\d.]+ \. \w+ \. [\w-]+", listed.partition("elements")[2])

    def forget_leaks(self) -> None:
        inet("nft", "flush set ip leaks seen")

    def wireguard_server(self) -> List[str]:
        """WireGuard's far end; the lines of a file for this end, as a VPN provider gives it."""
        (server, server_public), (client, client_public) = key_pair(), key_pair()
        inet("ip", "link", "add", "wgs", "type", "wireguard")
        self.addCleanup(inet, "ip", "link", "del", "wgs", check=False)
        inet("wg", "set", "wgs", "listen-port", str(WG_PORT), "private-key", self.key_file(server))
        inet("wg", "set", "wgs", "peer", client_public, "allowed-ips", f"{WG_CLIENT}/32")
        inet("ip", "addr", "add", f"{WG_SERVER}/24", "dev", "wgs")
        inet("ip", "link", "set", "wgs", "up")
        return [
            *("[Interface]", f"PrivateKey = {client}", f"Address = {WG_CLIENT}/32", f"DNS = {PUBLIC_DNS}"),
            *("[Peer]", f"PublicKey = {server_public}", "AllowedIPs = 0.0.0.0/0", f"Endpoint = {FAR}:{WG_PORT}"),
        ]

    def vpn(self) -> VpnStatus:
        found = json_document(self.twinfi("vpn", "--json").stdout)
        assert conforms(found, VpnStatus), found
        return found

    def applied(self) -> VpnJson:
        info = self.vpn()["vpn"]
        assert info is not None, "devices don't go through a VPN"
        return info

    def assert_cut_off(self, phone: Phone) -> None:
        """``phone`` reaches nothing, by address, name or ping, and nothing it sends gets out."""
        self.forget_leaks()
        for _ in range(3):
            self.assertNotEqual(phone.curl(self.url, max_time=2).returncode, 0, "it reached the internet")
            phone.ping(self.lab.server_v4, count=1)
            for server in (self.lab.dns_v4, PUBLIC_DNS):
                asked = phone.sh("dig", "+short", "+time=1", "+tries=1", f"@{server}", VPN_NAME, check=False)
                self.assertNotIn(self.lab.server_v4, asked.stdout.split())
        self.assertEqual(self.leaked(), [], "something of it went out by this computer's own connection")

    def goes_by_vpn(self, phone: Phone, address: str) -> bool:
        seen = phone.curl(self.url, max_time=3)
        return seen.returncode == 0 and seen.stdout.strip().startswith(address)


@runtime
class WireGuardTest(VpnCase):
    """A VPN this computer connects itself: devices use it, or have no internet."""

    def setUp(self) -> None:
        super().setUp()
        self.lines = self.wireguard_server()
        self.addCleanup(run, ["ip", "link", "del", "wg0"], check=False)

    def connect(self) -> None:
        """As wg-quick does, but for this computer's own route."""
        values = dict(line.split(" = ", 1) for line in self.lines if " = " in line)
        run(["ip", "link", "add", "wg0", "type", "wireguard"])
        peer = ["peer", values["PublicKey"], "endpoint", values["Endpoint"], "allowed-ips", values["AllowedIPs"]]
        run(["wg", "set", "wg0", "private-key", self.key_file(values["PrivateKey"]), *peer])
        run(["ip", "addr", "add", values["Address"], "dev", "wg0"])
        run(["ip", "link", "set", "wg0", "up"])

    def test_every_device_with_iptables(self) -> None:
        self.every_device()

    def test_every_device_with_nftables(self) -> None:
        self.hide_iptables()
        self.every_device()

    def every_device(self) -> None:
        self.connect()
        hotspot = self.start()
        phone = self.phone
        lease = self.online(phone, hotspot)
        seen = f"{self.lab.server_v4} . tcp . {urlsplit(self.url).port}"
        self.assertIn(seen, self.leaked(), "the fake internet doesn't see what comes past the VPN")
        self.twinfi("vpn", "on", "wg0")
        self.forget_leaks()
        self.assertEqual(phone.fetch(self.url), WG_CLIENT, "it doesn't go through the VPN")
        self.assertEqual(self.applied()["state"], "on")
        # Names too: this one is known only behind the VPN, whichever server the phone asks.
        for server in (lease.dns[0], self.lab.dns_v4):
            self.assertEqual(phone.lookup(server, VPN_NAME), [self.lab.server_v4])
        self.assertEqual(self.leaked(), [])

        run(["ip", "link", "del", "wg0"])  # the VPN drops
        self.assert_cut_off(phone)
        self.assertEqual(self.applied()["state"], "down")
        self.connect()
        wait_until(lambda: self.goes_by_vpn(phone, WG_CLIENT), BACK, "devices to use the VPN again")
        self.assertEqual(self.leaked(), [])

        self.twinfi("vpn", "off")
        self.assertEqual(phone.fetch(self.url), self.lab.up_v4)
        self.twinfi("vpn", "on", "wg0")
        self.stop_and_check()

    def test_only_a_chosen_device(self) -> None:
        self.connect()
        hotspot = self.start()
        chosen, other = self.phones
        for phone in self.phones:
            self.online(phone, hotspot)
        self.twinfi("vpn", "on", "wg0", "--only", chosen.mac)
        self.assertEqual(chosen.fetch(self.url), WG_CLIENT)
        self.assertEqual(other.fetch(self.url), self.lab.up_v4)
        run(["ip", "link", "del", "wg0"])
        self.assert_cut_off(chosen)
        self.assertEqual(other.fetch(self.url), self.lab.up_v4, "the other one lost its internet too")
        self.stop_and_check()

    def test_started_before_the_vpn_is_up(self) -> None:
        self.configure(vpn="wg0")
        self.start()
        self.phone.join()
        self.phone.dhcp()
        self.assert_cut_off(self.phone)
        self.connect()
        wait_until(lambda: self.goes_by_vpn(self.phone, WG_CLIENT), BACK, "the device to use the VPN")
        self.assertEqual(self.leaked(), [])
        self.stop_and_check()


@runtime
class VpnFileTest(VpnCase):
    """A VPN added from its file: NetworkManager connects it, and again when it drops."""

    needs = (*VpnCase.needs, "nmcli", "openvpn", "openssl")

    def setUp(self) -> None:
        super().setUp()
        self.uplink_by_networkmanager()
        self.addCleanup(self.twinfi, "vpn", "delete", "home", check=False)
        self.addCleanup(self.twinfi, "vpn", "off", check=False)

    def uplink_by_networkmanager(self) -> None:
        """As on a desktop: NetworkManager starts OpenVPN over a connection to the internet of its own only."""
        up, address = self.lab.up_if, f"{self.lab.up_v4}/24"
        self.service("NetworkManager", on=False)
        NM_CONF.write_text(
            f"[keyfile]\nunmanaged-devices+=except:interface-name:{up}\n"
            f"[device-twinfi-runtime-uplink]\nmatch-device=interface-name:{up}\nmanaged=1\n",
            encoding="utf-8",
        )
        self.addCleanup(self.uplink_as_before)
        run(["systemctl", "start", "NetworkManager"])
        wait_until(self.networkmanager_runs, 30, "NetworkManager")
        settings = {
            "ipv4.method": "manual",
            "ipv4.addresses": address,
            "ipv4.gateway": FAR,
            "ipv4.route-metric": "30000",  # the last choice: a computer in CI has a real one
            "ipv4.routes": f"203.0.113.0/24 {FAR}",
            "ipv6.method": "ignore",
        }
        added = ["nmcli", "connection", "add", "save", "no", "type", "ethernet", "con-name", UPLINK, "ifname", up]
        run([*added, *(word for setting in settings.items() for word in setting)])
        run(["nmcli", "--wait", "30", "connection", "up", UPLINK])

    def uplink_as_before(self) -> None:
        """What setup.sh gave it: NetworkManager takes its own addresses and routes away."""
        up, far_v6 = self.lab.up_if, "2001:db8:100::2"
        run(["nmcli", "connection", "delete", UPLINK], check=False)
        run(["systemctl", "stop", "NetworkManager"])
        NM_CONF.unlink(missing_ok=True)
        run(["ip", "link", "set", up, "up"])
        run(["ip", "addr", "replace", f"{self.lab.up_v4}/24", "dev", up])
        run(["ip", "-6", "addr", "replace", f"{self.lab.up_v6}/64", "dev", up, "nodad"])
        run(["ip", "route", "replace", "203.0.113.0/24", "via", FAR, "dev", up])
        run(["ip", "route", "replace", "default", "via", FAR, "dev", up, "metric", "30000"])
        run(["ip", "-6", "route", "replace", "2001:db8:203::/48", "via", far_v6, "dev", up])

    @staticmethod
    def networkmanager_runs() -> bool:
        return run(["nmcli", "-t", "general"], check=False).returncode == 0

    def test_networkmanager_leaves_the_hotspot_alone(self) -> None:
        """Ubuntu Server's settings except every Wi-Fi device from the ones it leaves alone. Its wpa_supplicant
        let go of the hotspot's interface after hostapd had begun, so that it was deaf."""
        everything = Path("/etc/NetworkManager/conf.d/00-twinfi-runtime-wifi.conf")
        everything.write_text("[keyfile]\nunmanaged-devices=*,except:type:wifi\n", encoding="utf-8")
        self.addCleanup(run, ["nmcli", "general", "reload", "conf"], check=False)
        self.addCleanup(everything.unlink)
        run(["nmcli", "general", "reload", "conf"])
        run(["nm-online", "--wait-for-startup", "--timeout", "30"], check=False)  # it takes none before
        since = int(time.time())
        ap = self.start()["ap_interface"]
        said = run(["journalctl", "--unit=NetworkManager", f"--since=@{since}", "--output=cat"]).stdout
        self.assertIn(f"({ap}): new 802.11 Wi-Fi device", said)
        self.assertNotIn(f"device ({ap}): state change", said)

    def file(self, name: str, *lines: str) -> str:
        path = Path(self.keys.name, name)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def test_a_wireguard_file(self) -> None:
        self.used(self.file("home.conf", *self.wireguard_server()), WG_CLIENT)

    def test_a_server_that_does_not_answer(self) -> None:
        """What is tried shows at once, and disconnecting it ends that without waiting."""
        folder = Path(self.keys.name)
        run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=server"]
            + ["-keyout", str(folder / "key"), "-out", str(folder / "cert")]
        )
        inet("nft", "add table inet twinfi_rt_silent")  # nor does it refuse
        self.addCleanup(inet, "nft", "delete table inet twinfi_rt_silent", check=False)
        inet("nft", "add chain inet twinfi_rt_silent in { type filter hook input priority -5; }")
        inet("nft", "add rule inet twinfi_rt_silent in udp dport 1194 drop")
        given = ["client", "dev tun", "proto udp", f"remote {FAR} 1194", "nobind", "auth-user-pass"]
        given += ["<ca>", (folder / "cert").read_text(encoding="utf-8").strip(), "</ca>"]
        file = self.file("home.ovpn", *given)
        login = ["--username", "mia", "--password-stdin", "--no-connect"]
        self.twinfi("vpn", "import", file, *login, input="open sesame\n")
        shown = LAB_DIR / "vpn-connect.log"
        with shown.open("w") as out:
            connecting = subprocess.Popen(
                [twinfi_binary(), "vpn", "connect", "home", "--log"], stdout=out, stderr=out, env=self.twinfi_env
            )
        self.addCleanup(connecting.wait)
        self.addCleanup(connecting.kill)
        wait_until(lambda: "link remote: [AF_INET]" in shown.read_text(), 30, "OpenVPN's log")
        self.assertIn("▸ Reaching the server", shown.read_text())
        state = run(["nmcli", "-t", "connection", "show", "home"]).stdout
        self.assertRegex(state, r"(?m)^VPN.VPN-STATE:3 - ", "NetworkManager tells its state in another way")
        self.assertEqual([vpn["connecting"] for vpn in self.vpn()["vpns"] if vpn["name"] == "home"], [True])
        asked = time.monotonic()
        self.twinfi("vpn", "disconnect", "home")
        self.assertNotEqual(connecting.wait(20), 0)
        print(f"\n{self.id()}: gave up {time.monotonic() - asked:.1f} s after it was asked to")
        self.assertIn("disconnected meanwhile", shown.read_text())
        self.assertNotIn("open sesame", shown.read_text())
        self.assertEqual(
            run(["pgrep", "-f", "journalctl --follow"], check=False).stdout, "", "it still follows the log"
        )

    def test_an_openvpn_file_with_a_password(self) -> None:
        """One file with the certificate in it, and a name and password that are asked for."""
        folder = Path(self.keys.name)
        run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=server"]
            + ["-keyout", str(folder / "key"), "-out", str(folder / "cert"), "-addext", "extendedKeyUsage=serverAuth"]
            + ["-addext", "keyUsage=digitalSignature,keyCertSign"]
        )
        login = folder / "login.sh"
        login.write_text('#!/bin/sh\n[ "$(cat "$1")" = "$(printf \'mia\\nopen sesame\')" ]\n', encoding="utf-8")
        login.chmod(0o755)
        log = (LAB_DIR / "openvpn-server.log").open("w")
        self.addCleanup(log.close)
        server = subprocess.Popen(
            ["ip", "netns", "exec", INET, "openvpn", "--dev", "tun9", "--dev-type", "tun", "--port", "1194"]
            + ["--server", "10.8.0.0", "255.255.255.0", "--topology", "subnet", "--dh", "none"]
            + ["--ca", str(folder / "cert"), "--cert", str(folder / "cert"), "--key", str(folder / "key")]
            + ["--verify-client-cert", "none", "--username-as-common-name", "--script-security", "2"]
            + ["--auth-user-pass-verify", str(login), "via-file", "--keepalive", "2", "10"]
            + ["--push", "redirect-gateway def1", "--push", f"dhcp-option DNS {PUBLIC_DNS}"],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        ready = LAB_DIR / "openvpn-server.log"
        wait_until(lambda: "Initialization Sequence Completed" in ready.read_text(), 20, "the OpenVPN server")
        given = ["client", "dev tun", "proto udp", f"remote {FAR} 1194", "nobind", "auth-user-pass"]
        given += ["remote-cert-tls server", "<ca>", (folder / "cert").read_text(encoding="utf-8").strip(), "</ca>"]
        self.used(self.file("home.ovpn", *given), "10.8.0.", "--username", "mia", password="open sesame\n")

    def used(self, file: str, address: str, *options: str, password: str = "") -> None:
        hotspot = self.start()
        phone = self.phone
        self.online(phone, hotspot)
        if password:
            options = (*options, "--password-stdin")
        self.twinfi("vpn", "import", file, *options, input=password)
        found = [vpn for vpn in self.vpn()["vpns"] if vpn["name"] == "home"]
        self.assertEqual([(vpn["up"], vpn["imported"]) for vpn in found], [(True, True)], self.vpn())
        self.assertEqual(phone.fetch(self.url), self.lab.up_v4, "importing alone sends no device through it")
        self.twinfi("vpn", "on", "home")
        self.forget_leaks()
        self.assertTrue(self.goes_by_vpn(phone, address), phone.curl(self.url).stdout)
        self.assertEqual(phone.lookup(phone.dhcp().dns[0], VPN_NAME), [self.lab.server_v4])
        self.assertEqual(self.leaked(), [])

        self.twinfi("vpn", "disconnect", "home")
        self.assert_cut_off(phone)
        self.assertTrue(stays_false(lambda: self.goes_by_vpn(phone, address), 20), "it was connected again")
        shown = self.twinfi("vpn", "connect", "home", "--log").stdout
        self.assertRegex(shown, r"\d\d:\d\d:\d\d .*home", "NetworkManager's log isn't shown")
        if file.endswith(".ovpn"):
            self.assertIn("▸ Reaching the server", shown)
            self.assertIn("Initialization Sequence Completed", shown)
        self.assertTrue(self.goes_by_vpn(phone, address))

        # It drops by itself: twinfi connects it again.
        dropped = time.monotonic()
        if password:  # OpenVPN's program ends
            run(["pkill", "-f", f"openvpn .*--remote {FAR}"])
        else:
            run(["nmcli", "device", "disconnect", "home"], check=False)
            run(["ip", "link", "del", "home"], check=False)
        self.assertFalse(phone.fetch_or_none(self.url) == self.lab.up_v4, "it went past the VPN")
        wait_until(lambda: self.goes_by_vpn(phone, address), 2 * BACK, "twinfi to connect the VPN again")
        print(f"\n{self.id()}: connected again after {time.monotonic() - dropped:.0f} s")
        self.assertEqual(self.leaked(), [])

        self.stop_and_check()
        self.twinfi("vpn", "off")
        self.twinfi("vpn", "delete", "home")
        kept = [p.name for p in Path("/etc/NetworkManager/system-connections").glob("*") if "twinfi" in p.name]
        kept += [p.name for p in Path("/etc/twinfi/vpn").glob("*")]
        self.assertEqual(kept, [], "deleting it left these")
        self.assertFalse(Path("/sys/class/net/home").exists(), "its interface is still there")
