"""Starting the hotspot at boot under each init system."""

import unittest
import unittest.mock as mock


class AutostartTests(unittest.TestCase):
    def test_systemd(self) -> None:
        from tests.support import FakeShell
        from twinfi_cli.services import autostart

        FakeShell(["systemctl"]).on("systemctl", "is-active", rc=3).install(self)
        self.assertEqual(autostart.info("systemd"), {"init": "systemd", "enabled": True, "running": False})

    def test_openrc_and_unknown(self) -> None:
        from tests.support import FakeShell
        from twinfi_cli.services import autostart

        FakeShell(["rc-update"]).on("rc-update", "show", stdout="  twinfi | default\n  sshd | default").install(self)
        self.assertTrue(autostart.info("openrc")["enabled"])
        self.assertIsNone(autostart.info("runit")["enabled"])
        self.assertIn(autostart.detect_init(), ("systemd", "openrc", "runit", "unknown"))

    def test_detect_init(self) -> None:
        from pathlib import Path

        from twinfi_cli.services import autostart

        for present, expected in (
            ({"/run/systemd/system"}, "systemd"),
            ({"/run/openrc"}, "openrc"),
            ({"/etc/runit"}, "runit"),
            (set(), "unknown"),
        ):
            with mock.patch.object(Path, "is_dir", lambda self, p=present: str(self) in p):
                self.assertEqual(autostart.detect_init(), expected)
