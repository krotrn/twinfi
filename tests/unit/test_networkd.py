"""systemd-networkd is kept off the hotspot's interfaces, where it runs."""

from __future__ import annotations

import unittest

from tests.support import FakeShell, isolate_paths
from twinfi_cli.net import networkd

ACTIVE = ("systemctl", "is-active", "--quiet", "systemd-networkd.service")
RELOAD = ("networkctl", "reload")


class NetworkdTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.sh = FakeShell().install(self)

    def test_names_the_interfaces_before_any_other_file_does(self) -> None:
        networkd.keep_away("wlo1_ap", "wlo1_gu")
        self.assertEqual(networkd.conf_path().name, "00-twinfi.network")  # the first that matches counts
        text = networkd.conf_path().read_text()
        self.assertIn("[Match]\nName=wlo1_ap wlo1_gu\n\n[Link]\nUnmanaged=yes\n", text)
        self.assertEqual(networkd.conf_path().stat().st_mode & 0o777, 0o644)  # networkd isn't root
        self.assertTrue(self.sh.called(*RELOAD))

    def test_nothing_where_it_does_not_run(self) -> None:
        self.sh.on(*ACTIVE, rc=3)
        networkd.keep_away("wlo1_ap")
        self.assertFalse(networkd.conf_path().exists())
        self.assertFalse(self.sh.called("networkctl"), "asking it could start it")

    def test_release(self) -> None:
        networkd.keep_away("wlo1_ap")
        networkd.release()
        self.assertFalse(networkd.conf_path().exists())
        self.assertEqual(len(self.sh.matching(*RELOAD)), 2)
        networkd.release()
        self.assertEqual(len(self.sh.matching(*RELOAD)), 2, "there was nothing to undo")

    def test_release_after_networkd_was_stopped(self) -> None:
        networkd.keep_away("wlo1_ap")
        self.sh.on(*ACTIVE, rc=3)
        networkd.release()
        self.assertFalse(networkd.conf_path().exists())
        self.assertEqual(len(self.sh.matching(*RELOAD)), 1, "asking it could start it")
