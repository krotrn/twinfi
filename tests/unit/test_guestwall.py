from __future__ import annotations

import shutil
import unittest
from typing import List

from tests.support import FakeShell, isolate_paths
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import firewall, guestwall

GUEST, NET, GATEWAY = "wlo1_gu", "10.42.42.0/24", "10.42.42.1"
CAMPUS = "2: eth0    inet 192.168.1.23/24 brd x\n3: eth1    inet 203.0.113.9/25 brd x\n"


class GuestWallTests(unittest.TestCase):
    """What the rules let through was tried on real iptables and nftables; here, that they come and go."""

    def setUp(self) -> None:
        isolate_paths(self)

    def shell(self, *tools: str) -> FakeShell:
        sh = FakeShell([*tools]).install(self)
        sh.on("ip", "-4", "-o", "addr", "show", stdout=CAMPUS)
        return sh

    def build(self, plain_dns: bool = False) -> None:
        guestwall.apply(GUEST, NET, GATEWAY, plain_dns)

    def loaded(self, sh: FakeShell) -> List[str]:
        return [
            text or "" for call, text in zip(sh.calls, sh.inputs, strict=True) if call[0] in ("iptables-restore", "nft")
        ]

    def test_iptables(self) -> None:
        sh = self.shell("iptables", "ip6tables")
        self.build()
        self.build()  # nothing to change
        (added,) = self.loaded(sh)
        first = [line for line in added.splitlines() if " PREROUTING " in line and "REDIRECT" not in line]
        first.reverse()  # each was put in front of the last
        self.assertIn("--dport 67 -j ACCEPT", first[0])
        self.assertIn(f"! -s {NET} -j DROP", first[2])
        self.assertIn("! --dst-type UNICAST -j DROP", first[5])
        self.assertIn("-d 192.168.0.0/16 -j DROP", added)
        self.assertIn("-d 203.0.113.0/25 -j DROP", added)  # this computer's network, though not a private one
        self.assertNotIn("853", added)

        self.build(plain_dns=True)
        changed = self.loaded(sh)[1]
        self.assertEqual(changed.count("\n-I"), 2)  # the wall itself stays up
        self.assertNotIn("-D", changed)
        guestwall.clean_up()
        self.assertEqual(self.loaded(sh)[2].count("\n-D"), added.count("\n-I") + 2)
        self.assertFalse(paths.GUEST_SHARED.exists())
        guestwall.clean_up()
        self.assertEqual(len(self.loaded(sh)), 3)

    def test_what_a_killed_change_left_goes_one_by_one(self) -> None:
        sh = self.shell("iptables", "ip6tables")
        self.build()
        sh.on("iptables-restore", rc=1)
        guestwall.clean_up()
        self.assertEqual(sum("853" in call for call in sh.matching("iptables")), 2)
        self.assertFalse(paths.GUEST_SHARED.exists())

    def test_nftables(self) -> None:
        sh = self.shell("nft")
        self.build(plain_dns=True)
        (text,) = self.loaded(sh)
        self.assertLess(text.index(f"delete table ip {guestwall.TABLE}"), text.index("chain prerouting"))
        for rule in ("fib daddr type != unicast drop", "203.0.113.0/25 } drop", "dport 853 reject", "masquerade"):
            self.assertIn(rule, text)
        guestwall.clean_up()
        self.assertTrue(sh.called("nft", "delete", "table", "ip", guestwall.TABLE))
        # The hotspot's own rule against routing for others would drop what guests send, for good.
        self.assertIn(f'"{GUEST}"', firewall.NftablesBackend.ruleset("wlo1_ap", "192.168.42.0/24", fenced=True))

    def test_firewalld(self) -> None:
        sh = self.shell("firewall-cmd", "nft")
        self.build()
        self.assertNotIn("masquerade", self.loaded(sh)[0])  # its zones do
        self.assertTrue(sh.called("firewall-cmd", "--zone=trusted", f"--add-interface={GUEST}"))
        self.build(plain_dns=True)
        guestwall.clean_up()
        self.assertTrue(sh.called("firewall-cmd", "--zone=trusted", f"--remove-interface={GUEST}"))
        self.assertEqual(sum("--add-rule" in call for call in sh.calls), sum("--remove-rule" in c for c in sh.calls))

    def test_no_wall_no_guests(self) -> None:
        sh = self.shell("iptables", "ip6tables")
        sh.on("iptables-restore", rc=1, stderr="no such module")
        with self.assertRaisesRegex(SetupError, "no such module"):
            self.build()
        self.assertFalse(paths.GUEST_SHARED.exists())

    def test_nothing_comes_in_by_ipv6(self) -> None:
        """Another program, such as systemd-networkd, may give the interface the IPv6 it was denied."""
        sh = self.shell("iptables", "ip6tables")
        self.build()
        self.build(plain_dns=True)
        (added,) = [call for call in sh.matching("ip6tables") if "-I" in call]
        self.assertEqual(added[:6], ["ip6tables", "-w", "-t", "mangle", "-I", "PREROUTING"])
        self.assertEqual(added[-4:], ["-i", GUEST, "-j", "DROP"])
        guestwall.clean_up()
        self.assertEqual(sh.matching("ip6tables")[1:], [["-D" if arg == "-I" else arg for arg in added]])

        sh = self.shell("nft")
        self.build()
        self.assertRegex(self.loaded(sh)[0], rf'(?s)table ip6 {guestwall.TABLE} {{.*prerouting.*"{GUEST}" drop')
        guestwall.clean_up()
        self.assertTrue(sh.called("nft", "delete", "table", "ip6", guestwall.TABLE))

    def test_ipv6_that_cannot_be_kept_out(self) -> None:
        sh = self.shell("iptables")
        with self.assertRaisesRegex(SetupError, "ip6tables is missing"):
            self.build()
        self.assertFalse(paths.GUEST_SHARED.exists())
        sh = self.shell("iptables", "ip6tables")
        sh.on("ip6tables", rc=1, stderr="no such module")
        with self.assertRaisesRegex(SetupError, "no such module"):
            self.build()

    def test_a_kernel_without_ipv6(self) -> None:
        shutil.rmtree(paths.IPV6_CONF)
        self.shell("iptables")
        self.build()
        guestwall.clean_up()
        sh = self.shell("nft")
        self.build()
        self.assertNotIn("ip6", self.loaded(sh)[0])

    def test_another_network_gets_a_wall_of_its_own(self) -> None:
        sh = self.shell("nft")
        self.build()
        guestwall.apply(GUEST, "172.30.42.0/24", "172.30.42.1", False)
        self.assertEqual(sum(call[:2] == ["nft", "delete"] for call in sh.calls), 2)  # its IPv4 and IPv6 tables
        self.assertIn("172.30.42.0/24", self.loaded(sh)[-1])
