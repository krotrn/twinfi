from __future__ import annotations

import json
import unittest
from typing import Dict, List

from tests.support import FakeShell
from twinfi_cli.net import vpnlink

ARPING = ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"]
TUNNEL = ["POINTOPOINT", "NOARP", "UP", "LOWER_UP"]


def link(name: str, kind: str = "", flags: List[str] = TUNNEL, **more: object) -> Dict[str, object]:
    return {"ifname": name, "mtu": 1420, "flags": flags, **({"linkinfo": {"info_kind": kind}} if kind else {}), **more}


class VpnLinkTests(unittest.TestCase):
    def shell(self, *links: Dict[str, object], own: str = "wlo1") -> FakeShell:
        sh = FakeShell(["resolvectl", "nmcli", "wg"]).install(self)
        sh.on("ip", "-d", "-j", "link", "show", stdout=json.dumps(links))
        sh.on(
            "ip", "-4", "route", "get", stdout=f"1.1.1.1 via 192.168.1.1 dev {own} src 192.168.1.2 uid 0\n    cache\n"
        )
        return sh

    def names(self) -> List[str]:
        return [tunnel.name for tunnel in vpnlink.tunnels()]

    def test_what_a_vpn_is(self) -> None:
        self.shell(
            link("lo", flags=["LOOPBACK", "UP"]),
            link("wlo1", flags=ARPING),
            link("br0", "bridge", ARPING),
            link("vnet0", "tun", ARPING, master="br0"),  # a virtual machine's
            link("wg0", "wireguard"),
            link("tun0", "tun"),
            link("tap0", "tun", ARPING),
            link("wg1", "wireguard", ["POINTOPOINT", "NOARP"]),
            link("wwan0", flags=TUNNEL),
            {"ifname": "odd"},
        )
        self.assertEqual(self.names(), ["wg0", "tun0", "tap0", "wg1", "wwan0"])
        self.assertEqual([t.up for t in vpnlink.tunnels()], [True, True, True, False, True])
        self.assertEqual([t.point_to_point for t in vpnlink.tunnels()], [True, True, False, True, True])

    def test_an_ip_that_cannot_say(self) -> None:
        sh = self.shell()
        for text in ("", "Option -j is unknown", "{}"):
            with self.subTest(text):
                sh.on("ip", "-d", "-j", "link", "show", stdout=text)
                self.assertEqual(vpnlink.tunnels(), [])

    def test_the_one_named(self) -> None:
        self.shell(link("wg0", "wireguard"), link("wg1", "wireguard", ["NOARP"]))
        found, problem = vpnlink.find("wg0")
        self.assertEqual((found.name if found else None, problem), ("wg0", None))
        for name in ("wg1", "tun9"):
            self.assertEqual(vpnlink.find(name), (None, f"The VPN {name} isn't up."))

    def test_auto(self) -> None:
        wg0, wg1, ts, tap = (
            link("wg0", "wireguard"),
            link("wg1", "wireguard"),
            link("tailscale0", "tun"),
            link("tap0", "tun", ARPING),
        )
        for case, links, own, current, expected in (
            ("the only one", [wg0], "wlo1", None, "wg0"),
            ("the one this computer uses", [wg0, wg1], "wg1", "wg0", "wg1"),
            ("the one until now", [wg0, wg1], "wlo1", "wg1", "wg1"),
            ("which of them isn't known", [wg0, wg1], "wlo1", "wg2", None),
            ("tailscale reaches your devices only", [ts], "wlo1", None, None),
            ("unless it is an exit node", [ts], "tailscale0", None, "tailscale0"),
            ("a virtual machine's", [tap, wg0], "wlo1", None, "wg0"),
            ("mobile internet is no VPN", [link("ppp0", "ppp"), link("wwan0")], "ppp0", None, None),
            ("none", [], "wlo1", None, None),
        ):
            with self.subTest(case):
                self.shell(*links, own=own)
                found, problem = vpnlink.find("auto", current)
                self.assertEqual(found.name if found else None, expected)
                self.assertEqual(problem is None, expected is not None)

    def test_the_internet_connection_itself_is_no_vpn(self) -> None:
        links = (link("ppp0", "ppp"), link("ppp1", "ppp"), link("wwan0"), link("wg0", "wireguard"))
        for case, own, default, vpns in (
            ("PPPoE", "ppp0", "default dev ppp0 scope link\n", ["ppp1", "wwan0", "wg0"]),
            ("PPPoE under a VPN", "wg0", "default dev ppp0 scope link\n", ["ppp1", "wwan0", "wg0"]),
            ("mobile", "wwan0", "default via 10.0.0.1 dev wwan0\n", ["ppp0", "ppp1", "wg0"]),
            ("WiFi", "wlo1", "default via 192.168.1.1 dev wlo1\n", ["ppp0", "ppp1", "wwan0", "wg0"]),
            ("a VPN", "wg0", "default dev wg0\ndefault via 192.168.1.1 dev wlo1\n", ["ppp0", "ppp1", "wwan0", "wg0"]),
        ):
            with self.subTest(case):
                self.shell(*links, own=own).on("ip", "-4", "route", "show", "default", stdout=default)
                self.assertEqual(self.names(), vpns)
                found, problem = vpnlink.find("ppp0")
                self.assertEqual(found is not None, "ppp0" in vpns)
                self.assertEqual("own internet connection" in str(problem), "ppp0" not in vpns)

    def test_a_vpn_over_ppp_that_everything_goes_through(self) -> None:
        sh = self.shell(link("ppp0", "ppp"), own="ppp0")  # L2TP, over the WiFi
        default = "default dev ppp0 metric 50\ndefault via 192.168.1.1 dev wlo1 metric 600\n"
        server = "203.0.113.5 via 192.168.1.1 dev wlo1 metric 50\n"  # some VPN's, maybe another's
        sh.on("ip", "-4", "route", "show", stdout=default + server)
        sh.on("ip", "-4", "route", "show", "default", stdout=default)
        sh.on("ip", "-4", "-o", "addr", "show", "dev", "ppp0", stdout="9: ppp0 inet 10.0.0.2 peer 10.0.0.1/32")
        active = ("nmcli", "-t", "-f", "UUID,TYPE", "connection", "show", "--active")
        for connections, address, vpns in (
            ("", "10.0.0.2/32", []),  # without NetworkManager no one can say
            ("u1:802-11-wireless\nu2:pppoe", "10.0.0.2/32", []),
            ("u1:802-11-wireless\nu2:vpn", "10.9.9.9/32", []),  # another VPN
            ("u1:802-11-wireless\nu2:vpn", "10.0.0.2/32", ["ppp0"]),
        ):
            with self.subTest((connections, address)):
                sh.on(*active, stdout=connections)
                sh.on("nmcli", "-g", "IP4.ADDRESS", "connection", "show", "u2", stdout=address)
                self.assertEqual(self.names(), vpns)
        self.assertIsNone(vpnlink.refusal("ppp0"))
        self.assertEqual(vpnlink.find("auto")[0], None)  # still not taken without being named

    def test_dns(self) -> None:
        sh = self.shell()
        self.assertEqual(vpnlink.dns_servers("wg0"), list(vpnlink.PUBLIC_DNS))
        sh.on("nmcli", "-g", "IP4.DNS", stdout="10.9.0.1 | 10.9.0.2\n")
        self.assertEqual(vpnlink.dns_servers("wg0"), ["10.9.0.1", "10.9.0.2"])
        sh.on("resolvectl", "dns", "wg0", stdout="Link 5 (wg0): 10.2.0.1 fd00::1 10.2.0.1\n")
        self.assertEqual(vpnlink.dns_servers("wg0"), ["10.2.0.1"])

    def test_a_network_has_a_gateway(self) -> None:
        sh = self.shell()
        sh.on("ip", "-4", "route", "show", "table", "all", stdout="0.0.0.0/1 via 10.8.0.1 dev tap0\n")
        tap = vpnlink.Tunnel("tap0", "tun", 1500, True, point_to_point=False)
        self.assertEqual(vpnlink.gateway(tap), "10.8.0.1")
        sh.on("ip", "-4", "route", "show", "table", "all", stdout="10.8.0.0/24 dev tap0\n")
        self.assertIsNone(vpnlink.gateway(tap))
        ours = "default via 10.8.0.9 table 7477 metric 1\n"
        pushed = "10.20.0.0/16 via 10.8.0.7 dev tap0\n"
        for text, expected in (
            (ours, None),  # what twinfi put there itself says nothing
            (pushed, None),  # another network's
            (ours + pushed + "0.0.0.0/1 via 10.8.0.1 dev tap0\n", "10.8.0.1"),
            (pushed + "default via 10.8.0.2 proto static metric 50\n", "10.8.0.2"),
        ):
            with self.subTest(text):
                sh.on("ip", "-4", "route", "show", "table", "all", stdout=text)
                self.assertEqual(vpnlink.gateway(tap), expected)
        self.assertIsNone(vpnlink.gateway(vpnlink.Tunnel("wg0", "wireguard", 1420, True, True)))

    def test_a_wireguard_for_some_addresses(self) -> None:
        sh = self.shell()
        wg0 = vpnlink.Tunnel("wg0", "wireguard", 1420, True, True)
        for allowed, short in (
            ("KEY=\t0.0.0.0/0 ::/0\n", False),
            ("KEY=\t0.0.0.0/1 128.0.0.0/1\n", False),
            ("", False),  # not known
            ("KEY=\t10.0.0.0/8\n", True),
        ):
            with self.subTest(allowed):
                sh.on("wg", "show", "wg0", "allowed-ips", stdout=allowed)
                self.assertEqual(vpnlink.shortfall(wg0) is not None, short)
        self.assertIsNone(vpnlink.shortfall(vpnlink.Tunnel("tun0", "tun", 1500, True, True)))
