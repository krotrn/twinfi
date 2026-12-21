"""IPv6 for the hotspot's devices: a ULA prefix, router advertisements and NAT66 (hostapd and p2p)."""

import ipaddress
import json
import shutil
import unittest
import unittest.mock as mock
from typing import List

from tests.support import FakeShell, isolate_paths, start_patch
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import iface, ipv6

AP = "wlo1_ap"


def sysctl(*parts: str) -> str:
    return (paths.IPV6_CONF.joinpath(*parts)).read_text().strip()


class PrefixTests(unittest.TestCase):
    def test_a_stable_unique_local_prefix(self) -> None:
        net = ipv6.pick("4c4c4544004d", [])
        self.assertEqual(net.prefixlen, 64)
        self.assertTrue(net.subnet_of(ipaddress.IPv6Network("fd00::/8")))
        self.assertEqual(net, ipv6.pick("4c4c4544004d", []))  # the same on every start
        self.assertNotEqual(net, ipv6.pick("another-machine", []))

    def test_avoids_a_network_in_use(self) -> None:
        first = ipv6.pick("m", [])
        second = ipv6.pick("m", [first])
        self.assertNotEqual(first, second)
        self.assertEqual(first.supernet(16), second.supernet(16))  # another subnet of the same prefix

    def test_without_a_machine_id_still_unique_local(self) -> None:
        self.assertTrue(ipv6.pick(None, []).subnet_of(ipaddress.IPv6Network("fd00::/8")))

    def test_every_subnet_taken(self) -> None:
        with self.assertRaises(SetupError):
            ipv6.pick("m", [ipaddress.IPv6Network("fd00::/8")])

    def test_the_prefix_never_changes_between_versions(self) -> None:
        # Devices keep their addresses only while the prefix is made the same way: a change to how
        # it is derived renumbers every device after an upgrade.
        self.assertEqual(str(ipv6.pick("4c4c4544004d", [])), "fd98:1cec:a877:42::/64")
        self.assertEqual(str(ipv6.pick("4c4c4544004d", [ipv6.pick("4c4c4544004d", [])])), "fd98:1cec:a877:43::/64")

    def test_networks_in_use(self) -> None:
        text = "2: wlo1    inet6 2001:db8:1::5/64 scope global\n3: x inet6 fe80::1/64 scope link\nfd42::/48 dev wg0"
        self.assertEqual([str(n) for n in ipv6.parse_networks(text)], ["2001:db8:1::/64", "fe80::/64", "fd42::/48"])

    def test_a_route_to_everywhere_is_no_network_in_use(self) -> None:
        # ::/0 overlaps every prefix: counted, no prefix could ever be picked. A malformed
        # address is skipped, and those after it still count.
        text = "::/0 dev wg0 table 51820\n1:2:3:4:5:6:7:8:9/64 dev x\nfd42::/48 dev wg0"
        self.assertEqual([str(n) for n in ipv6.parse_networks(text)], ["fd42::/48"])

    def test_the_machine_prefix_avoids_the_networks_in_use(self) -> None:
        isolate_paths(self)
        paths.MACHINE_ID.parent.mkdir(parents=True, exist_ok=True)
        paths.MACHINE_ID.write_text("4c4c4544004d\n")
        sh = FakeShell(["ip"]).install(self)
        sh.on("ip", "-6", "-o", "addr", "show", stdout="2: wlo1    inet6 fd98:1cec:a877:42::9/64 scope global\n")
        sh.on("ip", "-6", "route", "show", "table", "all", stdout="fd98:1cec:a877:43::/64 dev wg0 metric 1024\n")
        self.assertEqual(str(ipv6.machine_prefix()), "fd98:1cec:a877:44::/64")


class UplinkTests(unittest.TestCase):
    """The interface the kernel would send IPv6 to the internet through, as ``ip route get`` says."""

    def setUp(self) -> None:
        isolate_paths(self)

    def route(self, stdout: str = "", rc: int = 0, stderr: str = "") -> FakeShell:
        sh = FakeShell(["ip"]).install(self)
        return sh.on("ip", "-6", "route", "get", ipv6.PROBE, stdout=stdout, rc=rc, stderr=stderr)

    def test_the_interface_with_a_route_to_the_internet(self) -> None:
        self.route(f"{ipv6.PROBE} from :: via fe80::1 dev wlo1 proto ra src 2001:db8:1::5 metric 600 pref medium\n")
        self.assertEqual(ipv6.uplinks(), ["wlo1"])

    def test_policy_routing_counts(self) -> None:
        # wg-quick's default route is in a table of its own, behind an ip rule: route get follows it.
        self.route(f"{ipv6.PROBE} from :: dev wg0 table 51820 src 2001:db8:9::2 metric 1024 pref medium\n")
        self.assertEqual(ipv6.uplinks(), ["wg0"])

    def test_not_without_a_global_address_to_send_from(self) -> None:
        # A router can advertise a default route and only a unique local prefix: NAT66 would
        # then have no address to send devices' traffic from.
        self.route(f"{ipv6.PROBE} from :: via fe80::1 dev wlo1 proto ra src fd00:1::7 metric 600 pref medium\n")
        self.assertEqual(ipv6.uplinks(), [])
        self.route(f"{ipv6.PROBE} from :: via fe80::1 dev wlo1 proto ra metric 600 pref medium\n")
        self.assertEqual(ipv6.uplinks(), [])

    def test_not_a_route_that_goes_nowhere(self) -> None:
        self.route(f"unreachable {ipv6.PROBE} from :: dev lo proto kernel src 2001:db8::1 metric 4294967295\n")
        self.assertEqual(ipv6.uplinks(), [])

    def test_none(self) -> None:
        self.route(rc=2, stderr="RTNETLINK answers: Network is unreachable")
        self.assertEqual(ipv6.uplinks(), [])

    def test_not_a_route_of_another_type(self) -> None:
        # Any route but a plain one names its type first, whatever device it names.
        self.route(f"prohibit {ipv6.PROBE} from :: dev wg0 proto static src 2001:db8::1 metric 1024\n")
        self.assertEqual(ipv6.uplinks(), [])

    def test_not_the_loopback(self) -> None:
        self.route(f"{ipv6.PROBE} from :: dev lo table local proto kernel src 2001:db8::1 metric 0\n")
        self.assertEqual(ipv6.uplinks(), [])

    def test_output_it_cant_read_is_no_uplink(self) -> None:
        self.route(f"{ipv6.PROBE} from :: via fe80::1 dev wlo1 src not-an-address metric 600\n")
        self.assertEqual(ipv6.uplinks(), [])
        self.route(f"{ipv6.PROBE} from :: src 2001:db8::5 metric 600\n")  # no device
        self.assertEqual(ipv6.uplinks(), [])


class LinkLocalTests(unittest.TestCase):
    def test_assigning_the_ipv4_address_keeps_the_link_local_one(self) -> None:
        # Router advertisements are sent from the link-local address, which the kernel makes
        # only when the link comes up; hostapd has brought it up already.
        sh = FakeShell(["ip"]).install(self)
        iface.assign_address(AP, "192.168.12.1/24")
        self.assertEqual(sh.matching("ip", "addr", "flush"), [])
        self.assertIn(["ip", "-4", "addr", "flush", "dev", AP], sh.calls)
        self.assertIn(["ip", "-6", "addr", "flush", "dev", AP, "scope", "global"], sh.calls)  # an earlier one's


class ShareTests(unittest.TestCase):
    NET = ipaddress.IPv6Network("fd12:3456:789a:42::/64")

    def setUp(self) -> None:
        isolate_paths(self)
        for dev, accept_ra, forwarding in (
            ("wlo1", "1", "0"),
            ("enp3s0", "0", "0"),
            ("default", "1", "0"),  # what an interface plugged in later starts with
            ("virbr0", "0", "1"),  # libvirt's: forwards on its own
            (AP, "1", "0"),
        ):
            paths.IPV6_CONF.joinpath(dev).mkdir(parents=True)
            paths.IPV6_CONF.joinpath(dev, "accept_ra").write_text(accept_ra + "\n")
            paths.IPV6_CONF.joinpath(dev, "forwarding").write_text(forwarding + "\n")
        real = ipv6._write

        def write(path: str, value: str) -> None:  # as the kernel: "all" sets every interface's, and default's
            real(path, value)
            if path == str(paths.IPV6_CONF / "all" / "forwarding"):
                for each in paths.IPV6_CONF.glob("*/forwarding"):
                    each.write_text(value + "\n")

        patcher = mock.patch.object(ipv6, "_write", side_effect=write)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_iptables(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(record["prefix"], "fd12:3456:789a:42::/64")
        self.assertEqual(record["gateway"], "fd12:3456:789a:42::1")
        self.assertEqual(record["backend"], "iptables")
        nat = sh.matching("ip6tables", "-w", "-t", "nat", "-I", "POSTROUTING")
        self.assertEqual(len(nat), 1)
        self.assertIn("MASQUERADE", nat[0])
        inputs = [" ".join(c) for c in sh.matching("ip6tables", "-w", "-t", "filter", "-I", "INPUT")]
        self.assertTrue(any("--dport 547" in c for c in inputs))  # DHCPv6, for DNS
        self.assertTrue(any("ipv6-icmp" in c for c in inputs))  # router solicitations
        # replace: an address a crashed run left behind is no error
        self.assertIn(["ip", "-6", "addr", "replace", "fd12:3456:789a:42::1/64", "dev", AP, "nodad"], sh.calls)
        self.assertEqual(sysctl("all", "forwarding"), "1")
        # Forwarding makes the kernel ignore router advertisements, unless accept_ra is 2: this
        # computer would lose its own IPv6. Every interface that takes them (1) is changed, and
        # the default for those to come; not the hotspot's, where devices mustn't configure it.
        accept = [sysctl(dev, "accept_ra") for dev in ("wlo1", "enp3s0", "default", AP)]
        self.assertEqual(accept, ["2", "0", "2", "1"])

        ipv6.unshare(AP, record)
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))  # every rule it added, and no other
        self.assertEqual((sysctl("all", "forwarding"), sysctl("wlo1", "accept_ra")), ("0", "1"))
        self.assertEqual(sysctl("default", "accept_ra"), "1")
        # Writing "all" sets every interface's forwarding: those that differed are put back after.
        self.assertEqual(record.get("forwarding_kept"), {"virbr0": "1"})
        self.assertEqual(sysctl("virbr0", "forwarding"), "1")

    def test_changes_dont_outlive_a_crash(self) -> None:
        # Killed after share, before the state was saved: the next start finds forwarding on and
        # accept_ra at 2. What they were first is kept in /run, so its stop still puts them back.
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        record = ipv6.share(AP, self.NET)
        ipv6.unshare(AP, record)
        # The rules and the address the crashed run added are taken away before they're added again.
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        self.assertEqual(len(sh.matching("ip", "-6", "addr", "del", "fd12:3456:789a:42::1/64", "dev", AP)), 2)
        self.assertEqual(sysctl("all", "forwarding"), "0")
        self.assertEqual((sysctl("wlo1", "accept_ra"), sysctl("default", "accept_ra")), ("1", "1"))
        self.assertEqual(sysctl("virbr0", "forwarding"), "1")
        self.assertFalse(paths.IPV6_SHARED.exists())

    def test_a_stop_without_the_record_still_puts_them_back(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        with self.assertLogs("twinfi_cli.net.ipv6", "INFO") as logs:
            ipv6.clean_up()  # the state was never saved
        self.assertIn(f"left on {AP}.", logs.output[0])
        self.assertEqual((sysctl("all", "forwarding"), sysctl("wlo1", "accept_ra")), ("0", "1"))
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        ipv6.clean_up()  # nothing left: does nothing
        self.assertEqual(len(sh.matching("ip6tables", "-w", "-t", "nat", "-D")), 1)

    def test_a_running_hotspot_with_a_damaged_state_keeps_its_ipv6(self) -> None:
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        paths.STATE_PATH.write_text("{not json")  # may be a hotspot that still runs
        ipv6.clean_up()
        self.assertEqual(sysctl("all", "forwarding"), "1")
        self.assertTrue(paths.IPV6_SHARED.exists())

    def test_an_interface_gone_is_nothing_to_put_back(self) -> None:
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        shutil.rmtree(paths.IPV6_CONF / "wlo1")  # a USB uplink unplugged while it ran
        ipv6.unshare(AP, record)
        self.assertFalse(paths.IPV6_SHARED.exists())
        paths.IPV6_CONF.joinpath("all", "forwarding").write_text("1\n")  # Docker, later
        ipv6.clean_up()
        self.assertEqual(sysctl("all", "forwarding"), "1")

    def test_a_failed_change_puts_back_the_others(self) -> None:
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        real = ipv6._write

        def write(path: str, value: str) -> None:
            if "wlo1" in path:
                raise OSError("read-only file system")
            real(path, value)

        with mock.patch.object(ipv6, "_write", side_effect=write), self.assertRaises(SetupError):
            ipv6.share(AP, self.NET)
        self.assertEqual(sysctl("default", "accept_ra"), "1")
        self.assertEqual(sysctl("all", "forwarding"), "0")

    def test_isolate_drops_routing_between_devices_first(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET, isolate=True)
        forward = [c[c.index("FORWARD") + 2 :] for c in sh.matching("ip6tables", "-w", "-t", "filter", "-I", "FORWARD")]
        self.assertEqual(forward[-1][:4], ["-i", AP, "-o", AP])  # inserted last: first in the chain
        ipv6.unshare(AP, record)
        self.assertEqual(len(sh.matching("ip6tables", "-w", "-t", "filter", "-D", "FORWARD")), 5)

    def test_devices_cant_be_reached_from_outside(self) -> None:
        # Forwarding is on: a host on the uplink's network could route to the prefix through here.
        # Each rule is inserted first, so the drop, inserted before the accepts, ends up after them.
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        forward = [c[c.index("FORWARD") + 2 :] for c in sh.matching("ip6tables", "-w", "-t", "filter", "-I", "FORWARD")]
        drop = next(i for i, r in enumerate(forward) if r[:2] == ["-o", AP] and r[-1] == "DROP")
        self.assertTrue(all(r[-1] == "ACCEPT" for r in forward[drop + 1 :]))
        self.assertEqual(len(forward[drop + 1 :]), 2)

    def test_this_computer_routes_nothing_else(self) -> None:
        # all/forwarding=1 makes every interface forward: those that didn't before may forward
        # only to the hotspot (libvirt's virbr0 forwarded already, and goes on as it was).
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        # IPv6 is forwarded only when all/forwarding is 1 (an interface's own forwarding doesn't):
        # it wasn't, so nothing was, and nothing but the hotspot's traffic may be now. That holds
        # for interfaces that come up later (a VPN) too.
        record = ipv6.share(AP, self.NET)
        self.assertIs(record.get("fenced"), True)
        fence = ["!", "-i", AP, "!", "-o", AP, "-m", "comment", "--comment", ipv6.COMMENT, "-j", "DROP"]
        self.assertIn(["ip6tables", "-w", "-t", "filter", "-I", "FORWARD", "1", *fence], sh.calls)
        ipv6.unshare(AP, record)
        self.assertIn(["ip6tables", "-w", "-t", "filter", "-D", "FORWARD", *fence], sh.calls)

    def test_nothing_fenced_when_it_routed_already(self) -> None:
        paths.IPV6_CONF.joinpath("all", "forwarding").write_text("1\n")
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        self.assertIs(ipv6.share(AP, self.NET).get("fenced"), False)
        self.assertFalse([c for c in sh.matching("ip6tables") if "!" in c and "-i" in c])

    def test_default_forwarding_is_put_back(self) -> None:
        paths.IPV6_CONF.joinpath("default", "forwarding").write_text("1\n")  # for interfaces to come
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.unshare(AP, ipv6.share(AP, self.NET))
        self.assertEqual(sysctl("default", "forwarding"), "1")

    def test_nftables(self) -> None:
        sh = FakeShell(["nft", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(record["backend"], "nftables")
        ruleset = sh.inputs[sh.calls.index(["nft", "-f", "-"])] or ""
        self.assertIn("table ip6 twinfi {", ruleset)
        self.assertIn("ip6 saddr fd12:3456:789a:42::/64 ip6 daddr != fd12:3456:789a:42::/64 masquerade", ruleset)
        established = ruleset.index(f'oifname "{AP}" ct state established,related accept')
        self.assertGreater(ruleset.index(f'oifname "{AP}" drop'), established)
        self.assertIn(f'iifname != "{AP}" oifname != "{AP}" drop', ruleset)
        ipv6.unshare(AP, record)
        self.assertIn(["nft", "delete", "table", "ip6", "twinfi"], sh.calls)

    def test_firewalld(self) -> None:
        sh = FakeShell(["firewall-cmd", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(record["backend"], "firewalld")
        added = [c for c in sh.matching("firewall-cmd", "--direct", "--add-rule") if c[3] == "ipv6"]
        self.assertTrue(any("MASQUERADE" in c for c in added))
        self.assertIn(["filter", "FORWARD", "2", "-o", AP, "-j", "DROP"], [c[4:] for c in added])
        self.assertIn(["filter", "FORWARD", "2", "!", "-i", AP, "!", "-o", AP, "-j", "DROP"], [c[4:] for c in added])
        ipv6.unshare(AP, record)
        removed = sh.matching("firewall-cmd", "--direct", "--remove-rule")
        self.assertEqual([c[3:] for c in removed], [c[3:] for c in reversed(added)])

    def test_a_failure_undoes_what_was_done(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        sh.on("ip6tables", "-w", "-t", "nat", "-I", rc=1, stderr="can't initialize ip6tables table `nat'")
        with self.assertRaisesRegex(SetupError, "NAT66|IPv6"):
            ipv6.share(AP, self.NET)
        self.assertEqual((sysctl("all", "forwarding"), sysctl("wlo1", "accept_ra")), ("0", "1"))
        self.assertFalse(sh.matching("ip", "-6", "addr", "replace"))

    def test_needs_ip6tables_next_to_iptables(self) -> None:
        FakeShell(["iptables", "ip"]).install(self)
        with self.assertRaisesRegex(SetupError, "ip6tables"):
            ipv6.share(AP, self.NET)
        self.assertEqual(sysctl("all", "forwarding"), "0")

    def test_unshare_never_fails(self) -> None:
        FakeShell(["ip"]).install(self)
        ipv6.unshare(AP, {})
        with self.assertLogs("twinfi_cli.net.ipv6", "WARNING") as logs:
            ipv6.unshare(AP, {"backend": "gone", "prefix": "fd00::/64", "gateway": "fd00::1"})
        self.assertIn("'gone'", logs.output[0])  # its rules may remain: the user is told which firewall

    # ── the exact rules: a wrong word in any of them and the devices have no IPv6, or too much ──

    def test_the_ip6tables_rules_in_the_order_the_chains_end_up(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET, isolate=True)
        prefix, tag = str(self.NET), ["-m", "comment", "--comment", ipv6.COMMENT]

        def chain(table: str, name: str) -> List[List[str]]:  # each is inserted first: the chain is the reverse
            return [c[7:] for c in reversed(sh.matching("ip6tables", "-w", "-t", table, "-I", name, "1"))]

        self.assertEqual(chain("nat", "POSTROUTING"), [["-s", prefix, "!", "-d", prefix, *tag, "-j", "MASQUERADE"]])
        self.assertEqual(
            chain("filter", "FORWARD"),
            [
                ["-i", AP, "-o", AP, *tag, "-j", "DROP"],  # isolate: devices can't reach each other
                ["-o", AP, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", *tag, "-j", "ACCEPT"],
                ["-i", AP, *tag, "-j", "ACCEPT"],
                ["-o", AP, *tag, "-j", "DROP"],  # nothing else reaches the devices
                ["!", "-i", AP, "!", "-o", AP, *tag, "-j", "DROP"],  # and nothing else is routed
            ],
        )
        self.assertEqual(
            chain("filter", "INPUT"),
            [
                ["-i", AP, "-p", "tcp", "--dport", "53", *tag, "-j", "ACCEPT"],
                ["-i", AP, "-p", "udp", "--dport", "53", *tag, "-j", "ACCEPT"],
                ["-i", AP, "-p", "udp", "--dport", "547", *tag, "-j", "ACCEPT"],
                ["-i", AP, "-p", "ipv6-icmp", *tag, "-j", "ACCEPT"],
            ],
        )
        self.assertEqual(len(sh.matching("ip6tables")), 10)  # and no other

    def test_the_nftables_ruleset(self) -> None:
        sh = FakeShell(["nft", "ip"]).install(self)
        ipv6.share(AP, self.NET, isolate=True)
        ruleset = sh.inputs[sh.calls.index(["nft", "-f", "-"])]
        prefix = str(self.NET)
        # The table is declared, then deleted and made again: whatever an earlier run left goes.
        expected = f"""table ip6 twinfi
delete table ip6 twinfi
table ip6 twinfi {{
    chain postrouting {{
        type nat hook postrouting priority srcnat; policy accept;
        ip6 saddr {prefix} ip6 daddr != {prefix} masquerade
    }}
    chain forward {{
        type filter hook forward priority filter - 1; policy accept;
        iifname "{AP}" oifname "{AP}" drop
        iifname "{AP}" accept
        oifname "{AP}" ct state established,related accept
        oifname "{AP}" drop
        iifname != "{AP}" oifname != "{AP}" drop
    }}
}}
"""
        self.assertEqual(ruleset, expected)

    def test_nftables_without_isolate_or_fence(self) -> None:
        paths.IPV6_CONF.joinpath("all", "forwarding").write_text("1\n")  # it routed already: no fence
        sh = FakeShell(["nft", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        ruleset = sh.inputs[sh.calls.index(["nft", "-f", "-"])] or ""
        self.assertNotIn(f'iifname "{AP}" oifname "{AP}" drop', ruleset)
        self.assertNotIn("!=" + f' "{AP}"', ruleset)
        self.assertIn(f'oifname "{AP}" drop\n    }}', ruleset)

    def test_the_firewalld_rules(self) -> None:
        sh = FakeShell(["firewall-cmd", "ip"]).install(self)
        ipv6.share(AP, self.NET, isolate=True)
        prefix = str(self.NET)
        added = [c[3:] for c in sh.matching("firewall-cmd", "--direct", "--add-rule")]
        # firewalld orders direct rules by priority: the isolating drop, the accepts, then the drops.
        self.assertEqual(
            added,
            [
                ["ipv6", "nat", "POSTROUTING", "0", "-s", prefix, "!", "-d", prefix, "-j", "MASQUERADE"],
                ["ipv6", "filter", "FORWARD", "0", "-i", AP, "-o", AP, "-j", "DROP"],
                ["ipv6", "filter", "FORWARD", "1", "-i", AP, "-j", "ACCEPT"],
                ["ipv6", "filter", "FORWARD", "1", "-o", AP, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED"]
                + ["-j", "ACCEPT"],
                ["ipv6", "filter", "FORWARD", "2", "-o", AP, "-j", "DROP"],
                ["ipv6", "filter", "FORWARD", "2", "!", "-i", AP, "!", "-o", AP, "-j", "DROP"],
            ],
        )

    def test_firewalld_without_isolate_or_fence(self) -> None:
        paths.IPV6_CONF.joinpath("all", "forwarding").write_text("1\n")
        sh = FakeShell(["firewall-cmd", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        added = [c[4:] for c in sh.matching("firewall-cmd", "--direct", "--add-rule")]
        self.assertNotIn(["filter", "FORWARD", "0", "-i", AP, "-o", AP, "-j", "DROP"], added)
        self.assertEqual(len(added), 4)

    # ── failures part way, and what is left to undo ──

    def test_a_rule_that_fails_part_way_takes_back_those_added(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        sh.on("ip6tables", "-w", "-t", "filter", "-I", "INPUT", rc=1, stderr="Couldn't load match `comment'")
        with self.assertRaisesRegex(SetupError, "NAT66"):
            ipv6.share(AP, self.NET)
        inserted = [(c[3], c[5], c[7:]) for c in sh.matching("ip6tables", "-w", "-t") if c[4] == "-I"]
        deleted = [(c[3], c[5], c[6:]) for c in sh.matching("ip6tables", "-w", "-t") if c[4] == "-D"]
        # The NAT rule and the forward chain's went in before the first INPUT rule failed: only
        # those come out, the last added first. The one that failed was never in.
        self.assertEqual(deleted, list(reversed(inserted[:-1])))
        self.assertEqual(len(deleted), 5)
        self.assertEqual(sysctl("all", "forwarding"), "0")
        self.assertFalse(paths.IPV6_SHARED.exists())

    def test_an_address_that_cant_be_assigned_undoes_the_rest(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        sh.on("ip", "-6", "addr", "replace", rc=2, stderr="RTNETLINK answers: Permission denied")
        with self.assertRaisesRegex(SetupError, "fd12:3456:789a:42::1 to " + AP):
            ipv6.share(AP, self.NET)
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        self.assertEqual((sysctl("all", "forwarding"), sysctl("wlo1", "accept_ra")), ("0", "1"))
        self.assertFalse(paths.IPV6_SHARED.exists())

    def test_a_kernel_without_ipv6_is_a_setup_error(self) -> None:
        shutil.rmtree(paths.IPV6_CONF)  # ipv6.disable=1
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        with self.assertRaisesRegex(SetupError, "IPv6 forwarding"):
            ipv6.share(AP, self.NET)

    def test_only_real_interfaces_take_accept_ra_2(self) -> None:
        # "all" and lo aren't uplinks: their accept_ra stays as it was.
        for dev in ("all", "lo"):
            paths.IPV6_CONF.joinpath(dev).mkdir(exist_ok=True)
            paths.IPV6_CONF.joinpath(dev, "accept_ra").write_text("1\n")
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(record.get("accept_ra_prev"), {"default": "1", "wlo1": "1"})
        self.assertEqual((sysctl("all", "accept_ra"), sysctl("lo", "accept_ra")), ("1", "1"))

    def test_an_interface_without_forwarding_isnt_noted(self) -> None:
        paths.IPV6_CONF.joinpath("wwan0").mkdir()  # it has no forwarding setting (yet)
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(record.get("forwarding_kept"), {"virbr0": "1"})
        ipv6.unshare(AP, record)
        self.assertFalse(paths.IPV6_SHARED.exists())

    def test_nothing_noted_to_put_back_when_it_routed_already(self) -> None:
        paths.IPV6_CONF.joinpath("all", "forwarding").write_text("1\n")
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        # Forwarding was on: nothing was changed, so a stop must change nothing either.
        self.assertEqual((record.get("forwarding_kept"), record.get("accept_ra_prev")), ({}, {}))
        self.assertEqual(sysctl("wlo1", "accept_ra"), "1")

    def test_a_stop_follows_the_journal_over_a_stale_record(self) -> None:
        # The saved state can lag what was done (killed in between): the journal in /run says
        # what to undo, and a stop given an empty record still undoes all of it.
        sh = FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        ipv6.share(AP, self.NET)
        ipv6.unshare("other", {})
        self.assertIn(["ip", "-6", "addr", "del", "fd12:3456:789a:42::1/64", "dev", AP], sh.calls)
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        self.assertEqual(sysctl("all", "forwarding"), "0")

    def test_a_restore_that_fails_keeps_the_journal_for_the_next_try(self) -> None:
        FakeShell(["iptables", "ip6tables", "ip"]).install(self)
        record = ipv6.share(AP, self.NET)
        self.assertEqual(paths.IPV6_SHARED.stat().st_mode & 0o777, 0o600)
        real = ipv6._write

        def write(path: str, value: str) -> None:
            if "wlo1" in path:
                raise PermissionError("operation not permitted")
            real(path, value)

        with mock.patch.object(ipv6, "_write", side_effect=write), self.assertLogs("twinfi_cli.net.ipv6") as logs:
            ipv6.unshare(AP, record)
        self.assertIn("wlo1 accept_ra=1", logs.output[0])
        self.assertTrue(paths.IPV6_SHARED.exists())  # what couldn't be put back is still known
        ipv6.clean_up()  # the next start's
        self.assertEqual(sysctl("wlo1", "accept_ra"), "1")
        self.assertFalse(paths.IPV6_SHARED.exists())


class JournalTests(unittest.TestCase):
    """The /run journal of what a share changed: read back whatever state it is in."""

    def setUp(self) -> None:
        self.root = isolate_paths(self)
        paths.IPV6_SHARED.parent.mkdir(parents=True, exist_ok=True)

    def journal(self, data: object) -> None:
        paths.IPV6_SHARED.write_text(json.dumps(data))

    def test_a_damaged_journal_is_none(self) -> None:
        damaged: List[object] = [
            [],
            {"ap": AP},
            {"ap": AP, "record": []},
            {"ap": "", "record": {}},
            {"ap": 5, "record": {}},
        ]
        for data in damaged:
            self.journal(data)
            self.assertIsNone(ipv6._remembered(), data)
        paths.IPV6_SHARED.write_text("{not json")
        self.assertIsNone(ipv6._remembered())

    def test_values_of_the_wrong_kind_are_left_out(self) -> None:
        self.journal(
            {
                "ap": AP,
                "record": {
                    "prefix": 64,
                    "backend": "iptables",
                    "isolated": "yes",
                    "fenced": True,
                    "forwarding_kept": {"virbr0": "1", "docker0": 1},
                    "accept_ra_prev": ["wlo1"],
                },
            }
        )
        left = ipv6._remembered()
        assert left is not None
        ap, record = left
        self.assertEqual(ap, AP)
        self.assertEqual((record["prefix"], record["backend"], record["gateway"]), ("", "iptables", ""))
        self.assertEqual((record["isolated"], record["fenced"]), (False, True))
        self.assertEqual((record["forwarding_kept"], record["accept_ra_prev"]), ({"virbr0": "1"}, {}))

    def test_a_journal_cant_write_outside_the_ipv6_settings(self) -> None:
        # Interface names are taken from a file: one that isn't a name is never a path to write.
        conf = self.root / "proc" / "conf"  # deep enough that "../../x" stays in the test's directory
        start_patch(self, mock.patch.object(paths, "IPV6_CONF", conf))
        conf.joinpath("wlo1").mkdir(parents=True)
        (self.root / "x").mkdir()
        names = {"..": "1", ".": "1", "": "1", "../../x": "1", "wlo1": "1"}
        self.journal({"ap": AP, "record": {"accept_ra_prev": names, "forwarding_kept": names}})
        FakeShell(["ip"]).install(self)
        ipv6.clean_up()
        self.assertEqual(sorted(p.name for p in conf.parent.iterdir()), ["conf"])
        self.assertEqual(sorted(p.name for p in conf.iterdir()), ["wlo1"])
        self.assertEqual(list((self.root / "x").iterdir()), [])
        self.assertEqual(sysctl("wlo1", "accept_ra"), "1")
        self.assertFalse(paths.IPV6_SHARED.exists())  # the names that aren't are nothing to put back
