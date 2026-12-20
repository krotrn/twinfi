"""IPv6 for the hotspot's devices: a ULA prefix, router advertisements and NAT66 (hostapd and p2p)."""

import ipaddress
import shutil
import unittest
import unittest.mock as mock

from tests.support import FakeShell, isolate_paths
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

    def test_networks_in_use(self) -> None:
        text = "2: wlo1    inet6 2001:db8:1::5/64 scope global\n3: x inet6 fe80::1/64 scope link\nfd42::/48 dev wg0"
        self.assertEqual([str(n) for n in ipv6.parse_networks(text)], ["2001:db8:1::/64", "fe80::/64", "fd42::/48"])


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
        ipv6.clean_up()  # the state was never saved
        self.assertEqual((sysctl("all", "forwarding"), sysctl("wlo1", "accept_ra")), ("0", "1"))
        ops = [c[4] for c in sh.matching("ip6tables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        ipv6.clean_up()  # nothing left: does nothing
        self.assertEqual(len(sh.matching("ip6tables", "-w", "-t", "nat", "-D")), 1)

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
        ipv6.unshare(AP, {"backend": "gone", "prefix": "fd00::/64", "gateway": "fd00::1"})
