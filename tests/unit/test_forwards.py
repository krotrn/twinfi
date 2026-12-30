from __future__ import annotations

import sys
import unittest
from typing import List

from tests.support import FakeShell, isolate_paths
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import forwards, ports
from twinfi_cli.schema import ForwardJson

AP = "wlo1_ap"


def web(port: int = 8080, protocol: str = "tcp") -> ForwardJson:
    return {"port": port, "protocol": protocol, "address": "192.168.42.50", "to_port": 80}


class ForwardsTests(unittest.TestCase):
    """The rules themselves were tried on real iptables and nftables; here, that they come and go."""

    def setUp(self) -> None:
        isolate_paths(self)

    def test_iptables_undoes_what_it_did(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        forwards.apply(AP, [web(), web(53, "udp")])
        added = sh.matching("iptables")
        self.assertEqual(len(added), 4)
        self.assertIn("192.168.42.50:80", added[0])
        forwards.clean_up()
        self.assertEqual([a[5:6] + a[7:] for a in added], [a[5:] for a in sh.matching("iptables")[4:]])
        self.assertFalse(paths.FORWARDS_SHARED.exists())
        forwards.clean_up()  # nothing left to undo
        self.assertEqual(len(sh.matching("iptables")), 8)

    def test_new_forwards_replace_the_old(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        forwards.apply(AP, [web()])
        forwards.apply(AP, [web(9000)])
        self.assertEqual(sum("-D" in call for call in sh.calls), 2)
        forwards.apply(AP, [])
        self.assertEqual(sum("-D" in call for call in sh.calls), 4)

    def test_nftables(self) -> None:
        sh = FakeShell(["nft"]).install(self)
        forwards.apply(AP, [web()])
        loaded = sh.inputs[sh.calls.index(["nft", "-f", "-"])] or ""
        self.assertIn(f'iifname != "{AP}" fib daddr type local tcp dport 8080 dnat to 192.168.42.50:80', loaded)
        self.assertLess(loaded.index(f"delete table ip {forwards.TABLE}"), loaded.index("chain prerouting"))
        forwards.clean_up()
        self.assertTrue(sh.called("nft", "delete", "table", "ip", forwards.TABLE))

    def test_firewalld(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 10.0.0.1 dev eth0")
        sh.on("firewall-cmd", "--get-zone-of-interface=eth0", stdout="public")
        port = "port=8080:proto=tcp:toport=80:toaddr=192.168.42.50"
        mine = port.replace("8080", "9000")
        sh.on("firewall-cmd", "--zone=public", f"--query-forward-port={port}", rc=1)
        sh.on("firewall-cmd", "--zone=public", f"--query-forward-port={mine}", rc=0)
        forwards.apply(AP, [web(), web(9000)])
        self.assertTrue(sh.called("firewall-cmd", "--zone=public", f"--add-forward-port={port}"))
        forwards.clean_up()
        self.assertTrue(sh.called("firewall-cmd", "--zone=public", f"--remove-forward-port={port}"))
        for action in ("add", "remove"):  # it was there before twinfi, so it stays
            self.assertFalse(sh.called("firewall-cmd", "--zone=public", f"--{action}-forward-port={mine}"))

    def test_firewalld_cannot_forward(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        with self.assertRaisesRegex(SetupError, "on no network"):  # not silently nothing
            forwards.apply(AP, [web()])
        # Its forwards aren't only for this computer's address: in the hotspot's zone they'd catch every device's.
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 10.0.0.1 dev eth0")
        sh.on("firewall-cmd", "--get-zone-of-interface=eth0", stdout="trusted")
        with self.assertRaisesRegex(SetupError, "zone “trusted”"):
            forwards.apply(AP, [web()])

    def test_open_connections_end_with_the_forward(self) -> None:
        sh = FakeShell(["iptables", "conntrack"]).install(self)
        forwards.apply(AP, [web()])
        forwards.apply(AP, [web(), web(9000)])  # one more: those through the first go on
        self.assertEqual(sh.matching("conntrack"), [])
        forwards.apply(AP, [web(9000)])
        ended = "conntrack -D -p tcp --orig-port-dst 8080 --reply-port-src 80 --reply-src 192.168.42.50"
        self.assertEqual(sh.matching("conntrack"), [ended.split()])

    def test_a_failure_leaves_nothing(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        sh.on("iptables", "-w", "-t", "filter", rc=1, stderr="No chain")
        with self.assertRaises(SetupError):
            forwards.apply(AP, [web()])
        self.assertTrue(sh.called("iptables", "-w", "-t", "nat", "-D"))
        self.assertFalse(paths.FORWARDS_SHARED.exists())

    def test_a_damaged_record_is_forgotten(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        paths.RUN_DIR.mkdir(exist_ok=True)
        for text in ("{", "[]", '{"backend": 5}'):
            paths.FORWARDS_SHARED.write_text(text)
            forwards.clean_up()
        self.assertEqual(sh.calls, [])

    def test_ports_programs_here_use(self) -> None:
        paths.PROC_NET.mkdir()

        def table(*rows: str) -> str:
            return "\n".join(["  sl  local_address rem_address   st", *rows, "junk"])

        listening: List[str] = ["0: 00000000:0016 00000000:0000 0A", "1: 0100007F:0277 00000000:0000 0A"]
        (paths.PROC_NET / "tcp").write_text(table(*listening, "2: 0A00A8C0:C350 0A00A8C0:0050 01"))
        (paths.PROC_NET / "udp6").write_text(table("0: 00000000000000000000000000000000:14E9 0:0 07"))
        self.assertTrue(ports.in_use(22, "tcp"))
        self.assertFalse(ports.in_use(631, "tcp"))  # only for this computer itself
        self.assertFalse(ports.in_use(50000, "tcp"))  # a connection, not a server
        self.assertTrue(ports.in_use(5353, "udp"))
        self.assertFalse(ports.in_use(22, "udp"))

    def test_what_answers_at_one_address(self) -> None:
        self.assertFalse(ports.answers_at("192.168.42.1", 53))  # nothing to read
        paths.PROC_NET.mkdir()
        number = int.from_bytes(bytes([192, 168, 42, 1]), sys.byteorder)
        rows = ["head", "0: 00000000:0035 0:0 07", "1: 017AA8C0:0035 0:0 07"]  # everywhere; libvirt's own
        rows.append(f"2: 00000000:C350 {number:08X}:0035 01")  # a program here that asks it
        (paths.PROC_NET / "udp").write_text("\n".join(rows) + "\n")
        self.assertFalse(ports.answers_at("192.168.42.1", 53))
        (paths.PROC_NET / "udp").write_text("\n".join(["head", f"0: {number:08X}:0035 0:0 07", *rows[1:]]) + "\n")
        self.assertTrue(ports.answers_at("192.168.42.1", 53))
        self.assertFalse(ports.answers_at("192.168.42.1", 67))


if __name__ == "__main__":
    unittest.main()
