import signal
import sys
import tempfile
import time
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import List, Optional

from tests.support import FakeShell, isolate_paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import supervisor

DAEMON = """#!{python}
import os, sys, time
pid = os.fork()
if pid:
    open(sys.argv[2], "w").write(str(pid))
    sys.exit(0)
os.setsid()
time.sleep(30)
"""


class PidfileSupervisorTests(unittest.TestCase):
    def test_start_running_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "fakedaemon"
            exe.write_text(DAEMON.format(python=sys.executable))
            exe.chmod(0o755)
            pidfile = Path(td) / "d.pid"
            d = supervisor.Daemon("fakedaemon", [str(exe)], [str(exe), "-P", str(pidfile)], pidfile)
            sup = supervisor.PidfileSupervisor()
            sup.start(d)
            for _ in range(50):
                if sup.running(d):
                    break
                time.sleep(0.05)
            self.assertTrue(sup.running(d))
            self.assertEqual(sup.logs(d), "")
            sup.stop(d)
            self.assertFalse(sup.running(d))
            self.assertFalse(pidfile.exists())

    def test_stop_waits_until_it_has_let_go_of_everything(self) -> None:
        """An exiting process has no command line any more, but still its sockets."""
        states = iter(["R (running)", "D (disk sleep)", "Z (zombie)"])
        looked: List[str] = []

        def read_text(path: Path, *_args: object, **_kwargs: object) -> str:
            if path.name != "status":
                return "4242"  # the pidfile
            looked.append(next(states))
            return f"Name:\thostapd\nState:\t{looked[-1]}\n"

        command_lines = iter([b"hostapd\0", b"hostapd\0"])
        with (
            mock.patch.object(Path, "read_text", read_text),
            mock.patch.object(Path, "read_bytes", lambda _path: next(command_lines, b"")),
            mock.patch("time.sleep"),
            mock.patch("os.kill") as sent,
        ):
            supervisor.PidfileSupervisor().stop(supervisor.Daemon("hostapd", [], [], Path("/nowhere/d.pid")))
        self.assertEqual(looked, ["R (running)", "D (disk sleep)", "Z (zombie)"], "it didn't wait for the end")
        sent.assert_called_once_with(4242, signal.SIGTERM)

    def test_pidfile_pointing_at_other_process_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pidfile = Path(td) / "d.pid"
            pidfile.write_text("1")  # init: never ours
            d = supervisor.Daemon("hostapd", [], [], pidfile)
            self.assertFalse(supervisor.PidfileSupervisor().running(d))
            with mock.patch("os.kill") as kill:
                supervisor.PidfileSupervisor().stop(d)
            kill.assert_not_called()

    def stopping(self, matches: List[bool], kill: Optional[OSError] = None) -> List[int]:
        """The signals ``stop`` sends to a daemon that is there as long as ``matches`` says."""
        with tempfile.TemporaryDirectory() as td:
            pidfile = Path(td) / "d.pid"
            pidfile.write_text("4242")
            answers = iter(matches)
            with (
                mock.patch.object(supervisor, "_pid_matches", side_effect=lambda *_: next(answers, matches[-1])),
                mock.patch("time.sleep"),
                mock.patch("os.kill", side_effect=kill) as sent,
            ):
                supervisor.PidfileSupervisor().stop(supervisor.Daemon("hostapd", [], [], pidfile))
            self.assertFalse(pidfile.exists())
        self.assertEqual({call.args[0] for call in sent.call_args_list}, {4242})
        return [call.args[1] for call in sent.call_args_list]

    def test_stop_kills_a_daemon_that_ignores_the_first_signal(self) -> None:
        self.assertEqual(self.stopping([True, True, False]), [signal.SIGTERM])
        self.assertEqual(self.stopping([True]), [signal.SIGTERM, signal.SIGKILL])

    def test_stop_when_the_daemon_has_just_exited(self) -> None:
        self.assertEqual(self.stopping([True], kill=ProcessLookupError()), [signal.SIGTERM])

    def test_a_pidfile_of_a_process_that_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pidfile = Path(td) / "d.pid"
            for content in ("999999999", "not a pid"):
                pidfile.write_text(content)
                self.assertFalse(supervisor.PidfileSupervisor().running(supervisor.Daemon("x", [], [], pidfile)))

    def test_start_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = supervisor.Daemon("x", [], [sys.executable, "-c", "raise SystemExit(1)"], Path(td) / "p")
            with self.assertRaises(SetupError):
                supervisor.PidfileSupervisor().start(d)


class SystemdSupervisorTests(unittest.TestCase):
    def test_commands(self) -> None:
        sh = FakeShell().install(self)
        sh.on("systemctl", "is-active", rc=3)
        sh.on("journalctl", stdout="line1\nline2")
        d = supervisor.Daemon("hostapd", ["hostapd", "/run/c"], ["hostapd", "-B"], Path("/x"))
        sup = supervisor.SystemdSupervisor()
        sup.start(d)
        run = sh.matching("systemd-run")[0]
        self.assertIn("--unit=twinfi-hostapd.service", run)
        self.assertEqual(run[-2:], ["hostapd", "/run/c"])
        self.assertFalse(sup.running(d))
        self.assertEqual(sup.logs(d), "line1\nline2")
        sup.stop(d)
        self.assertTrue(sh.called("systemctl", "stop", "twinfi-hostapd.service"))

    def test_isolated_tests_never_reach_the_hosts_systemd(self) -> None:
        isolate_paths(self)
        FakeShell(["systemd-run"]).install(self)  # as on a systemd host
        with mock.patch.object(Path, "is_dir", return_value=True):
            self.assertIsInstance(supervisor.get(), supervisor.PidfileSupervisor)

    def test_get(self) -> None:
        self.assertIsInstance(supervisor.get("systemd"), supervisor.SystemdSupervisor)
        self.assertIsInstance(supervisor.get("pidfile"), supervisor.PidfileSupervisor)
        FakeShell([]).install(self)
        with mock.patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("TWINFI_SUPERVISOR", None)
            self.assertIsInstance(supervisor.get(), supervisor.PidfileSupervisor)
            FakeShell(["systemd-run"]).install(self)
            for booted, kind in ((True, "systemd"), (False, "pidfile")):  # systemd-run alone isn't enough
                with mock.patch.object(Path, "is_dir", return_value=booted):
                    self.assertEqual(supervisor.get().kind, kind)


if __name__ == "__main__":
    unittest.main()
