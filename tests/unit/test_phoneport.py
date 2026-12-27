"""The way through the firewall to the page for phones."""

from __future__ import annotations

import unittest
import unittest.mock as mock
from typing import List, Sequence

from tests.support import isolate_paths
from twinfi_cli.core import paths, shell
from twinfi_cli.net import firewall, phoneport


class FirewalldTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.zone = "nm-shared"
        self.already = False
        self.ran: List[List[str]] = []
        for patcher in (
            mock.patch.object(firewall, "detect", return_value=firewall.FirewalldBackend()),
            mock.patch.object(shell, "run", side_effect=self.run_tool),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, argv: Sequence[str], **_more: object) -> shell.Result:
        self.ran.append(list(argv))
        if argv[1].startswith("--get-zone-of-interface"):
            return shell.Result(list(argv), 0, f"{self.zone}\n", "")
        if "--query-port=8443/tcp" in argv:
            return shell.Result(list(argv), 0 if self.already else 1, "", "")
        return shell.Result(list(argv), 0, "", "")

    def test_the_zone_networkmanager_uses_gets_the_port(self) -> None:
        phoneport.open_port("wlo1_ap", 8443)
        self.assertIn(["firewall-cmd", "--zone=nm-shared", "--add-port=8443/tcp"], self.ran)
        phoneport.close_port()
        self.assertEqual(self.ran[-1], ["firewall-cmd", "--zone=nm-shared", "--remove-port=8443/tcp"])
        self.assertFalse(paths.PHONE_PORT_SHARED.exists())

    def test_what_is_open_already_stays_open(self) -> None:
        for zone, already in (("trusted", False), ("", False), ("nm-shared", True)):
            with self.subTest(zone=zone, already=already):
                self.zone, self.already = zone, already
                phoneport.open_port("wlo1_ap", 8443)
                phoneport.close_port()
        self.assertEqual([argv for argv in self.ran if "port=8443/tcp" in argv[-1] and "query" not in argv[-1]], [])

    def test_a_removal_that_was_killed_is_not_forgotten(self) -> None:
        """systemd ends the page together with the iptables that removes its rule: `twinfi stop` does it then."""
        for backend, tool in ((firewall.IptablesBackend(), "iptables"), (firewall.FirewalldBackend(), "firewall-cmd")):
            for ended, forgotten in ((-15, False), (124, False), (1, True), (0, True)):  # 1: it wasn't there
                with self.subTest(tool=tool, ended=ended), mock.patch.object(firewall, "detect", return_value=backend):
                    phoneport.open_port("wlo1_ap", 8443)
                    result = shell.Result([tool], ended, "", "")
                    with mock.patch.object(shell, "run", return_value=result) as run:
                        phoneport.close_port()
                    self.assertEqual(run.call_args.args[0][0], tool)
                    self.assertEqual(not paths.PHONE_PORT_SHARED.exists(), forgotten)
                    phoneport.close_port()
                    self.assertFalse(paths.PHONE_PORT_SHARED.exists())
                    if not forgotten:
                        self.assertEqual(self.ran[-1][0], tool, "the rule stayed")


if __name__ == "__main__":
    unittest.main()
