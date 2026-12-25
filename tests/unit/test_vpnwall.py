from __future__ import annotations

import json
import re
import unittest
import unittest.mock as mock
from typing import List, Optional, Sequence, Set

from tests.support import FakeShell, isolate_paths, start_patch
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import ports, vpnlink, vpnwall
from twinfi_cli.net.vpnlink import Tunnel

AP, GUEST, GATEWAY, NET = "wlo1_ap", "wlo1_gu", "192.168.42.1", "192.168.42.0/24"
MAC = "aa:bb:cc:dd:ee:ff"
WG = Tunnel("wg0", "wireguard", 1420, True, True)


class VpnWallTests(unittest.TestCase):
    """What the rules let through was tried with network namespaces on iptables and nftables; here, that
    they come before anything else and go, and what they are for each case."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.answers = mock.Mock(return_value=True)
        self.found: Optional[Tunnel] = WG
        for name, value in (
            ("find", lambda *_: (self.found, None if self.found else "No VPN is up on this computer.")),
            ("dns_servers", lambda _: ["10.8.0.1"]),
            ("addresses", lambda _: ["10.8.0.2"]),
            ("shortfall", lambda _: None),
        ):
            start_patch(self, mock.patch.object(vpnlink, name, value))
        start_patch(self, mock.patch.object(ports, "wait_until_used", self.answers))
        self.used: Set[int] = set()  # the ports programs answer on
        start_patch(self, mock.patch.object(ports, "in_use", lambda port, _: port in self.used))
        self.supervisor = mock.Mock(running=mock.Mock(return_value=True))
        start_patch(self, mock.patch("twinfi_cli.net.supervisor.get", return_value=self.supervisor))

    def shell(self, *tools: str) -> FakeShell:
        sh = FakeShell([*tools]).install(self)
        for binary in ("iptables", "ip6tables"):
            sh.on(binary, "-w", "-t", "mangle", "-C", rc=1).on(binary, "-w", "-t", "nat", "-C", rc=1)
        return sh

    def loaded(self, sh: FakeShell, *tools: str) -> List[str]:
        """What was loaded into the firewall, in order."""
        return [text or "" for call, text in zip(sh.calls, sh.inputs, strict=True) if call[0] in tools and text]

    def up(self, macs: Optional[Sequence[str]] = None, setting: str = "auto") -> Optional[str]:
        vpnwall.close(AP, setting, macs)
        return vpnwall.open_up(GATEWAY, NET, [], None)

    def test_closed_first_nftables(self) -> None:
        sh = self.shell("nft")
        vpnwall.close(AP, "auto", None)
        (text,) = self.loaded(sh, "nft")
        self.assertLess(text.index("table ip6 twinfi_vpn"), text.index("table ip twinfi_vpn"))
        for name in (AP, GUEST):
            self.assertIn(f'iifname "{name}" drop', text)
            self.assertIn(f'iifname "{name}" udp dport 53 drop', text)
            self.assertIn(f'iifname "{name}" oifname != "{AP}" reject', text)
        self.assertNotIn("masquerade", text)
        self.assertFalse(sh.called("ip"))
        self.assertIsNone(vpnwall.through())
        assert vpnwall.dns() is not None

    def test_closed_first_iptables(self) -> None:
        sh = self.shell("iptables", "ip6tables")
        vpnwall.close(AP, "wg0", [MAC])
        v6, mangle, nat = self.loaded(sh, "ip6tables-restore", "iptables-restore")
        self.assertIn(f"-A twinfi_vpn_forward -i {AP} -m mac --mac-source {MAC.upper()} ! -o {AP} -j DROP", v6)
        self.assertIn(f"-A twinfi_vpn_forward -i {AP} -m mac --mac-source {MAC.upper()} -j DROP", mangle)
        self.assertIn(f"-A twinfi_vpn_forward -i {GUEST} -m mac --mac-source {MAC.upper()} -j DROP", mangle)
        self.assertIn(f"! -i wg0 -o {AP} -m conntrack --ctstate NEW", mangle)  # it's known what is outside
        self.assertIn("-I FORWARD 1 -m comment --comment twinfi -j twinfi_vpn_forward", mangle)
        self.assertNotIn("MASQUERADE", nat)

    def test_open_to_the_vpn_alone(self) -> None:
        sh = self.shell("nft")
        self.assertIsNone(self.up())
        text = self.loaded(sh, "nft")[-1]
        for rule in (
            f'iifname "{AP}" oifname != "wg0" drop',
            "size set 1380",
            'oifname "wg0" meta mark and 0x1000000 == 0x1000000 masquerade',
            f'ip saddr {GATEWAY} oifname != {{ "lo", "{AP}", "wg0" }} drop',
            'ip saddr { 10.8.0.2 } oifname != { "lo", "wg0" } tcp flags & rst == rst drop',
        ):
            self.assertIn(rule, text)
        routes = [" ".join(call) for call in sh.calls if call[0] == "ip"]
        self.assertLess(
            routes.index("ip -4 route replace unreachable default metric 9999 table 7477"),
            routes.index("ip -4 rule add pref 4900 fwmark 0x1000000/0x1000000 lookup 7477"),
        )
        self.assertIn("ip -4 route replace default dev wg0 metric 1 table 7477", routes)
        conf = paths.VPN_DNSMASQ_CONF.read_text()
        self.assertIn(f"server=10.8.0.1@{GATEWAY}\n", conf)
        self.assertIn("no-resolv\n", conf)
        self.assertEqual((vpnwall.through(), vpnwall.guests_ask()), ("wg0", f"{GATEWAY}#10153"))

    def test_the_vpn_goes_and_comes_back(self) -> None:
        sh = self.shell("nft")
        self.up()
        self.found = None
        self.assertEqual(vpnwall.open_up(GATEWAY, NET, [], None), "No VPN is up on this computer.")
        self.assertIn(f'iifname "{AP}" drop', self.loaded(sh, "nft")[-1])
        self.assertIn(["ip", "-4", "route", "del", "default", "metric", "1", "table", "7477"], sh.calls)
        self.assertIsNone(vpnwall.through())
        self.assertIn("ip saddr { 10.8.0.2 }", self.loaded(sh, "nft")[-1])  # its connections still get answers
        self.found = Tunnel("tap0", "tun", 1500, True, point_to_point=False)
        with mock.patch.object(vpnlink, "gateway", return_value="10.8.0.1"):
            self.assertIsNone(vpnwall.open_up(GATEWAY, NET, [], None))
        self.assertIn(
            [
                "ip",
                "-4",
                "route",
                "replace",
                "default",
                "via",
                "10.8.0.1",
                "dev",
                "tap0",
                "metric",
                "1",
                "table",
                "7477",
            ],
            sh.calls,
        )
        with mock.patch.object(vpnlink, "gateway", return_value=None):
            self.assertIn("no gateway", str(vpnwall.open_up(GATEWAY, NET, [], None)))
        self.assertIsNone(vpnwall.through())

    def test_failures_leave_the_wall(self) -> None:
        sh = self.shell("nft")
        vpnwall.close(AP, "auto", None)
        sh.on("ip", "-4", "route", "replace", rc=2, stderr="RTNETLINK answers: Operation not supported")
        with self.assertLogs("twinfi_cli.net.vpnwall", "WARNING"):
            self.assertIn("Devices can't be sent through it", str(vpnwall.open_up(GATEWAY, NET, [], None)))
        self.assertIsNone(vpnwall.through())  # so the watcher tries again
        self.assertFalse(sh.called("nft", "delete"))
        sh.on("nft", "-f", rc=1, stderr="Operation not permitted")
        sh.on("nft", "list", stdout="")
        with self.assertRaises(SetupError):
            vpnwall.close(AP, "wg0", None)

    def test_a_wall_that_cannot_be_built(self) -> None:
        sh = self.shell("nft")
        sh.on("nft", "-f", rc=1, stderr="Operation not permitted")
        with self.assertRaises(SetupError):
            vpnwall.close(AP, "auto", None)
        self.assertIsNone(vpnwall.remembered())
        self.shell("iptables")  # no ip6tables: IPv6 would go past the VPN
        with self.assertRaisesRegex(SetupError, "ip6tables is missing"):
            vpnwall.close(AP, "auto", None)
        self.assertIsNone(vpnwall.remembered())
        with mock.patch.object(vpnwall, "_remember", side_effect=OSError("disk full")), self.assertRaises(SetupError):
            vpnwall.close(AP, "auto", None)

    def test_other_devices_keep_the_vpn_while_some_change(self) -> None:
        sh = self.shell("nft")
        self.up()
        vpnwall.let_guests_ask()
        self.assertNotIn(f'iifname "{GUEST}" udp dport 53', self.loaded(sh, "nft")[-1])
        vpnwall.close(AP, "auto", [MAC])
        self.assertIn(f'iifname "{AP}" ether saddr {{ {MAC} }} oifname != "wg0" drop', self.loaded(sh, "nft")[-1])
        self.assertIsNone(vpnwall.guests_ask())
        vpnwall.close(AP, "auto", None)
        self.assertIn(f'iifname "{GUEST}" udp dport 53 drop', self.loaded(sh, "nft")[-1])  # until theirs asks the VPN's
        vpnwall.close(AP, "wg1", None)
        self.assertIn(f'iifname "{AP}" drop', self.loaded(sh, "nft")[-1])
        before = sh.matching("nft", "delete")
        vpnwall.close("wlan9_ap", "wg1", None)  # another hotspot's
        self.assertNotEqual(sh.matching("nft", "delete"), before)

    def list_loaded(self, sh: FakeShell) -> None:
        """Have nft list what was loaded last."""
        text = self.loaded(sh, "nft")[-1]
        for family in ("ip", "ip6"):
            table = text.partition(f"\ntable {family} twinfi_vpn {{")[2].partition("\n}")[0]
            sh.on("nft", "list", "table", family, "twinfi_vpn", stdout=table)

    def test_other_rules_than_remembered(self) -> None:
        """twinfi was killed between writing down the new devices and loading their rules."""
        other = "11:22:33:44:55:66"
        for tool in ("nft", "iptables"):
            with self.subTest(tool):
                sh = self.shell(tool, "ip6tables")
                self.up([MAC])
                if tool == "nft":
                    self.list_loaded(sh)
                else:
                    texts = self.loaded(sh, "ip6tables-restore", "iptables-restore")
                    for binary in ("iptables", "ip6tables"):
                        found = [t for c, t in zip(sh.calls, sh.inputs, strict=True) if c[0] == f"{binary}-restore"]
                        for table in ("mangle", "nat"):
                            last = [t for t in found if t and t.startswith(f"*{table}")][-1:]
                            saved = "\n".join(last).replace("-I ", "-A ").replace(" 1 -m comment", " -m comment")
                            sh.on(f"{binary}-save", "-t", table, stdout=saved)
                    self.assertTrue(texts)
                self.assertTrue(vpnwall.stands())
                with (
                    mock.patch.object(vpnwall, "_filter", side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    vpnwall.close(AP, "auto", [other])
                self.assertFalse(vpnwall.stands())
                before = len(self.loaded(sh, "nft", "iptables-restore"))
                vpnwall.close(AP, "auto", [other])
                self.assertGreater(len(self.loaded(sh, "nft", "iptables-restore")), before)
                self.assertIn(other, self.loaded(sh, "nft", "iptables-restore")[-1 if tool == "nft" else -2].lower())
                vpnwall.clean_up()

    def test_unsettled_rules_are_loaded_again(self) -> None:
        sh = self.shell("nft")
        with mock.patch.object(vpnwall, "_filters", return_value=True):
            for settled in (False, True):
                self.up()
                if settled:
                    vpnwall.settle()
                before = len(self.loaded(sh, "nft"))
                vpnwall.close(AP, "auto", None)
                self.assertEqual(len(self.loaded(sh, "nft")) > before, not settled)

    def test_the_rules_as_nft_lists_them(self) -> None:
        listed = """table ip twinfi_vpn {
\tchain forward {
\t\ttype filter hook forward priority filter - 2; policy accept;
\t\tiifname "wlo1_ap" ether saddr { 11:22:33:44:55:66, aa:bb:cc:dd:ee:ff,
\t\t\t\t\t     aa:bb:cc:dd:ee:00 } oifname != "wg0" drop
\t}
}
"""
        macs = "aa:bb:cc:dd:ee:00, 11:22:33:44:55:66, aa:bb:cc:dd:ee:ff"
        rule = f'iifname "wlo1_ap" ether saddr {{ {macs} }} oifname != "wg0" drop'
        self.assertEqual(vpnwall._nft_chains(listed), {"forward": [vpnwall._essence(rule)]})
        self.assertNotEqual(vpnwall._essence(rule), vpnwall._essence(rule.replace("wg0", "wg1")))

    def test_the_dnsmasq_that_does_not_answer(self) -> None:
        self.shell("nft")
        self.answers.return_value = False
        self.assertIn("didn't start", str(self.up()))
        self.assertIsNone(vpnwall.through())
        self.assertFalse(vpnwall.well(None))
        self.answers.return_value = True
        self.assertIsNone(self.up())

    def test_its_port_was_taken(self) -> None:
        self.shell("nft")
        self.up()
        self.supervisor.running.side_effect = [False, True]  # it died, and another program has its port
        self.used = {10153}
        self.assertIsNone(self.up())
        self.assertEqual(vpnwall.dns(), {"port": 10154, "macs": None})
        self.assertIn("port=10154\n", paths.VPN_DNSMASQ_CONF.read_text())
        self.supervisor.running.side_effect = [False, True]  # taken just then
        self.answers.side_effect = [False, True]
        self.assertIsNone(self.up())
        self.assertEqual(self.answers.call_count, 4)

    def test_well(self) -> None:
        sh = self.shell("nft")
        self.assertTrue(vpnwall.well(None))
        self.up()
        self.list_loaded(sh)
        rules = f"4900:\tfrom all fwmark 0x1000000/0x1000000 lookup 7477\n4901:\tfrom {GATEWAY} iif lo lookup 7477\n"
        sh.on("ip", "-4", "rule", "show", stdout=rules)
        table = f"default dev wg0 scope link metric 1 \nunreachable default metric 9999 \n{NET} dev {AP} scope link \n"
        sh.on("ip", "-4", "route", "show", "table", "7477", stdout=table)
        self.used = {10153}
        self.assertFalse(vpnwall.well(None))  # the devices' DNS isn't there yet
        vpnwall.settle()
        self.assertTrue(vpnwall.well(None))
        self.assertTrue(vpnwall.stands())
        self.assertFalse(vpnwall.dns_changed())
        for change in (
            mock.patch.object(vpnlink, "find", return_value=(None, "down")),
            mock.patch.object(vpnlink, "find", return_value=(Tunnel("wg0", "wireguard", 1280, True, True), None)),
            mock.patch.object(vpnlink, "addresses", return_value=["10.8.0.3"]),
            mock.patch.object(vpnlink, "gateway", return_value="10.8.0.7"),
        ):
            with change:
                self.assertFalse(vpnwall.well(None))
        self.used = set()
        self.assertFalse(vpnwall.well(None))
        self.used = {10153}
        self.supervisor.running.return_value = False
        self.assertFalse(vpnwall.well(None))
        self.supervisor.running.return_value = True
        sh.on("ip", "-4", "rule", "show", stdout=rules.splitlines()[0])
        self.assertFalse(vpnwall.well(None))

    def test_strict_rp_filter(self) -> None:
        self.shell("nft")
        for name, value in (("all", "1"), ("wg0", "0")):
            (paths.IPV4_CONF / name).mkdir(parents=True)
            (paths.IPV4_CONF / name / "rp_filter").write_text(f"{value}\n")
        own = paths.IPV4_CONF / "wg0" / "rp_filter"
        self.up()
        self.assertEqual(own.read_text(), "2\n")
        vpnwall.open_up(GATEWAY, NET, [], None)
        vpnwall.clean_up()
        self.assertEqual(own.read_text(), "0\n")
        self.up()
        own.unlink()  # with the VPN
        own.parent.rmdir()
        vpnwall.clean_up()
        self.assertIsNone(vpnwall.remembered())

    def test_a_zone_of_firewalld_that_is_choosy(self) -> None:
        sh = self.shell("firewall-cmd", "nft")
        sh.on("firewall-cmd", "--state", stdout="running")
        sh.on("firewall-cmd", f"--get-zone-of-interface={AP}", stdout="nm-shared")
        opened: Set[str] = set()

        def zone(argv: Sequence[str]) -> shell.Result:
            action, _, port = argv[2].partition("=")
            if action == "--add-port":
                opened.add(port)
            return shell.Result(argv, int(action == "--query-port" and port not in opened), "", "")

        sh.on("firewall-cmd", "--zone=nm-shared", fn=zone)
        self.up()
        self.up()
        self.assertEqual(len(sh.matching("firewall-cmd", "--zone=nm-shared", "--add-port=10153/udp")), 1)
        record = vpnwall.remembered()
        assert record is not None
        self.assertTrue(vpnwall._zone_is_open(record))
        self.used = {10153}
        opened.clear()  # firewall-cmd --reload
        self.assertFalse(vpnwall._zone_is_open(record))
        vpnwall.settle()
        with mock.patch.object(vpnwall, "_filters", return_value=True), mock.patch.object(vpnwall, "_routes"):
            self.assertFalse(vpnwall.well(None))
            self.up()
            vpnwall.settle()
            self.assertTrue(vpnwall.well(None))
        self.assertEqual(opened, {"10153/udp", "10153/tcp"})
        after = vpnwall.remembered()
        self.assertEqual(after and after["zone_ports"], record["zone_ports"])  # each once, to be undone
        vpnwall.clean_up()
        self.assertTrue(sh.called("firewall-cmd", "--zone=nm-shared", "--remove-port=10153/tcp"))

    def test_answers_only_go_on_to_the_hotspot(self) -> None:
        """Else, once its network is gone, they would be sent on by this computer's own way to the internet."""
        sh = self.shell("nft", "conntrack")
        self.up()
        text = self.loaded(sh, "nft")[-1]
        self.assertIn(f'iifname "{AP}" ct direction original ct mark set ct mark or 0x4000000', text)
        self.assertIn(f'oifname "wg0" ip saddr {GATEWAY} ct mark set ct mark or 0x4000000', text)
        back = "ct direction reply ct mark and 0x4000000 == 0x4000000"
        self.assertIn(f'{back} oifname != {{ "{AP}", "{GUEST}" }} drop', text)
        vpnwall.clean_up()
        self.assertTrue(sh.called("conntrack", "-D", "--mark", "0x4000000/0x4000000"))
        sh = self.shell("iptables", "ip6tables")
        self.up()
        text = self.loaded(sh, "iptables-restore")[-2]
        self.assertIn(f"-i {AP} -m conntrack --ctdir ORIGINAL -j CONNMARK --set-xmark 0x4000000/0x4000000", text)
        back = "-m conntrack --ctdir REPLY -m connmark --mark 0x4000000/0x4000000 -j"
        rules = [line for line in text.splitlines() if line.startswith("-A twinfi_vpn_forward") and back in line]
        self.assertEqual([rule.split()[-1] for rule in rules], ["RETURN", "RETURN", "DROP"])
        vpnwall.clean_up()
        self.assertFalse(sh.called("conntrack"))

    def test_undone(self) -> None:
        sh = self.shell("nft")
        vpnwall.clean_up()
        self.assertEqual(sh.calls, [])
        self.up()
        sh.on(
            "ip",
            "-4",
            "rule",
            "show",
            stdout="4900:\tfrom all fwmark 0x1000000/0x1000000 lookup 7477\n4900:\tx lookup 5\n",
        )
        vpnwall.clean_up()
        self.assertEqual(
            sh.matching("ip", "-4", "rule", "del"), [["ip", "-4", "rule", "del", "pref", "4900", "lookup", "7477"]]
        )
        for family in ("ip", "ip6"):
            self.assertIn(["nft", "delete", "table", family, "twinfi_vpn"], sh.calls)
        self.assertFalse(paths.VPN_SHARED.exists() or paths.VPN_DNSMASQ_CONF.exists())

    def test_a_record_that_makes_no_sense(self) -> None:
        paths.RUN_DIR.mkdir(parents=True)
        for text in ("", "{}", json.dumps({"ap": AP})):
            paths.VPN_SHARED.write_text(text)
            self.assertIsNone(vpnwall.remembered())
        vpnwall.clean_up()
        self.assertFalse(paths.VPN_SHARED.exists())

    def test_every_port_taken(self) -> None:
        self.shell("nft")
        with mock.patch("twinfi_cli.net.ports.in_use", return_value=True), self.assertRaises(SetupError):
            vpnwall.close(AP, "auto", None)

    def test_the_two_firewalls_agree(self) -> None:
        """Each has a rule for the same things: as many ways out dropped, sizes set and names refused."""
        self.shell("iptables", "ip6tables")
        self.up()
        record = vpnwall.remembered()
        assert record is not None
        ipt = " ".join(r for rules in vpnwall._iptables(record, False)["mangle"].values() for r in rules)
        nft = " ".join(r for rules in vpnwall._nft_rules(record, "ip").values() for r in rules)
        self.assertEqual(len(re.findall(r"! -o wg0 -j DROP", ipt)), len(re.findall(r'oifname != "wg0" drop', nft)))
        self.assertEqual(ipt.count("--dport 53"), nft.count("dport 53"))
