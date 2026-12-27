"""The guard that starts a watcher for a hotspot started by hand."""

import unittest
import unittest.mock as mock
from pathlib import Path

from tests.support import FakeShell
from twinfi_cli.net import supervisor
from twinfi_cli.services import guard, hotspot


class GuardTests(unittest.TestCase):
    def test_watcher_follows_the_method_setting_unless_one_was_given(self) -> None:
        self.assertNotIn("--method", guard.run_argv("/usr/bin/twinfi", hotspot.StartOptions()))
        argv = guard.run_argv("/usr/bin/twinfi", hotspot.StartOptions(method="p2p"))
        self.assertEqual(argv[argv.index("--method") + 1], "p2p")

    def setUp(self) -> None:
        self.sh = FakeShell()
        mock.patch("twinfi_cli.core.shell.run", self.sh).start()
        self.get_supervisor = mock.patch.object(supervisor, "get", return_value=mock.Mock(kind="systemd")).start()
        self.addCleanup(mock.patch.stopall)

    def test_launch_runs_the_watcher_as_a_transient_unit(self) -> None:
        self.sh.on("systemctl", "is-active", "--quiet", "twinfi.service", rc=3)
        opts = hotspot.StartOptions(method="hostapd", allow_disconnect=True, interface="wlo1")
        self.assertTrue(guard.launch("/usr/bin/twinfi", opts))
        run = next(c for c in self.sh.calls if c[0] == "systemd-run")
        self.assertIn("--unit=twinfi-watch.service", run)
        self.assertIn("--setenv=PYTHONUNBUFFERED=1", run)
        self.assertIn("Restart=on-failure", run)  # a crashed watcher comes back
        self.assertIn("StartLimitBurst=5", run)
        self.assertEqual(
            run[run.index("--") + 1 :],
            [
                "/usr/bin/twinfi",
                "run",
                "--wait-sta",
                "30",
                "--method",
                "hostapd",
                "--interface",
                "wlo1",
                "--allow-disconnect",
            ],
        )
        self.assertFalse(self.sh.called("systemctl", "stop"))  # would take the new hotspot down

    def test_not_launched_when_the_service_watches(self) -> None:
        self.assertFalse(guard.launch("/usr/bin/twinfi", hotspot.StartOptions()))
        self.assertFalse(self.sh.called("systemd-run"))

    def test_not_launched_without_systemd(self) -> None:
        self.get_supervisor.return_value = mock.Mock(kind="pidfile")
        self.assertFalse(guard.launch("/usr/bin/twinfi", hotspot.StartOptions()))
        self.assertFalse(guard.stop())
        self.assertEqual(self.sh.calls, [])

    def test_launch_failure_is_not_fatal(self) -> None:
        self.sh.on("systemctl", "is-active", rc=3).on("systemd-run", rc=1, stderr="no bus")
        self.assertFalse(guard.launch("/usr/bin/twinfi", hotspot.StartOptions()))

    def test_stop(self) -> None:
        self.assertTrue(guard.stop())
        self.assertTrue(self.sh.called("systemctl", "stop", "twinfi-watch.service"))
        self.sh.on("systemctl", "is-active", rc=3)
        self.assertFalse(guard.stop())

    def test_a_stop_reaches_the_watcher_alone(self) -> None:
        """By default systemd ends all that runs in the service, also the commands that take the hotspot down."""
        self.sh.on("systemctl", "is-active", rc=3)
        guard.launch("/usr/bin/twinfi", hotspot.StartOptions())
        self.assertIn("KillMode=mixed", next(c for c in self.sh.calls if c[0] == "systemd-run"))
        service = Path(guard.__file__).parents[1] / "data" / "twinfi.service"
        self.assertIn("KillMode=mixed", service.read_text(encoding="utf-8").splitlines())
