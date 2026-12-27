"""Command-layer paths not reached by the integration tests."""

import contextlib
import copy
import getpass
import io
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

from tests import documents
from tests.support import FakeShell, as_root, isolate_paths
from tests.unit.service_helpers import make_state
from twinfi_cli import cli
from twinfi_cli.cmd import clients as clients_cmd
from twinfi_cli.cmd import config as config_cmd
from twinfi_cli.cmd import hotspot as hotspot_cmd
from twinfi_cli.cmd.args import Args
from twinfi_cli.config import model
from twinfi_cli.core import output, shell
from twinfi_cli.core.errors import UsageError
from twinfi_cli.net import iface, supervisor
from twinfi_cli.schema import ClientJson
from twinfi_cli.services import hotspot, watch


class RunCommandTests(unittest.TestCase):
    def test_run_starts_a_watcher_with_signal_handlers(self) -> None:
        as_root(self)
        args = Args(method="hostapd", allow_disconnect=True, wait_sta=30.0, interface="wlo1")
        with mock.patch.object(watch, "Watcher") as watcher_cls:
            watcher_cls.return_value.run.return_value = 0
            self.assertEqual(hotspot_cmd.cmd_run(args), 0)
        opts = watcher_cls.call_args[0][0]
        self.assertEqual(
            (opts.method, opts.allow_disconnect, opts.wait_sta, opts.interface), ("hostapd", True, 30.0, "wlo1")
        )
        watcher_cls.return_value.install_signal_handlers.assert_called_once()


class WatcherLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        as_root(self)
        mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        self.addCleanup(mock.patch.stopall)
        self.guard = mock.patch.object(hotspot_cmd, "guard").start()
        self.hotspot = mock.patch.object(hotspot_cmd, "hotspot").start()

    def test_start_launches_the_watcher_after_the_hotspot(self) -> None:
        self.hotspot.current.return_value = None
        self.hotspot.start.return_value.state.subnet = None
        args = Args(method="auto", allow_disconnect=False, wait_sta=0.0, interface=None, json=True)
        with mock.patch.object(hotspot_cmd, "_apply_overrides"), mock.patch.object(hotspot_cmd, "json"):
            self.assertEqual(hotspot_cmd.cmd_start(args), 0)
        self.guard.stop.assert_called_once()  # a leftover watcher would race the start
        self.guard.launch.assert_called_once()

    def test_start_warns_when_idle_stop_has_no_watcher(self) -> None:
        self.hotspot.current.return_value = None
        self.guard.launch.return_value = False
        self.guard.service_watches.return_value = False
        args = Args(method="auto", allow_disconnect=False, wait_sta=0.0, interface=None, json=True)
        for minutes, warned in ((15, True), (None, False)):
            with (
                self.subTest(minutes=minutes),
                mock.patch.object(hotspot_cmd, "_apply_overrides"),
                mock.patch.object(hotspot_cmd, "json"),
                mock.patch.object(watch, "idle_minutes", return_value=minutes),
                mock.patch.object(output, "warn") as warn,
            ):
                self.assertEqual(hotspot_cmd.cmd_start(args), 0)
                self.assertEqual(warn.called, warned)
        self.guard.service_watches.return_value = True  # twinfi.service watches it
        with (
            mock.patch.object(hotspot_cmd, "_apply_overrides"),
            mock.patch.object(hotspot_cmd, "json"),
            mock.patch.object(watch, "idle_minutes", return_value=15),
            mock.patch.object(output, "warn") as warn,
        ):
            hotspot_cmd.cmd_start(args)
        warn.assert_not_called()

    def test_stop_stops_the_watcher_first(self) -> None:
        order: List[str] = []

        def stop_guard() -> bool:
            order.append("guard")
            return True

        self.hotspot.current.return_value = None
        self.guard.stop.side_effect = stop_guard
        self.hotspot.stop.side_effect = lambda: order.append("hotspot")
        self.assertEqual(hotspot_cmd.cmd_stop(Args()), 0)
        self.assertEqual(order, ["guard", "hotspot"])

    def test_restart_starts_as_before_with_the_active_profile(self) -> None:
        running = make_state()
        running.start_options = {"method": "p2p", "interface": "wlo1", "allow_disconnect": True, "profile": "travel"}
        self.hotspot.current.return_value = running
        self.hotspot.stop.return_value = running
        self.hotspot.StartOptions = hotspot.StartOptions
        self.hotspot.with_resume_options = hotspot.with_resume_options
        self.hotspot.start.return_value.state.subnet = None
        self.assertEqual(hotspot_cmd.cmd_restart(Args()), 0)
        self.hotspot.stop.assert_called_once()
        opts = self.hotspot.start.call_args[0][0]
        self.assertEqual((opts.method, opts.interface, opts.allow_disconnect), ("p2p", "wlo1", True))
        self.assertIsNone(opts.profile)  # `twinfi profile use` since then counts

    def test_restart_starts_a_hotspot_that_is_off(self) -> None:
        self.hotspot.current.return_value = None
        self.hotspot.stop.return_value = None
        self.hotspot.StartOptions = hotspot.StartOptions
        self.hotspot.start.return_value.state.subnet = None
        self.assertEqual(hotspot_cmd.cmd_restart(Args()), 0)
        self.hotspot.start.assert_called_once()


class ClientListTests(unittest.TestCase):
    def listing(self, *items: ClientJson) -> List[str]:
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            clients_cmd.print_clients(list(items), active=True)
        return [line.strip() for line in out.getvalue().splitlines() if line.strip()]

    def test_shows_the_data_used_since_the_start(self) -> None:
        phone = documents.client(
            "aa:bb:cc:dd:ee:ff", hostname="phone", download_bytes=2000, upload_bytes=500, used_bytes=9_000_000
        )
        header, row = self.listing(phone)[-2:]
        self.assertEqual(header.split()[:7], ["DEVICE", "MAC", "IP", "DOWN", "UP", "USED", "SIGNAL"])
        self.assertEqual(row.split()[3:9], ["2.0", "kB", "500", "B", "9.0", "MB"])

    def test_unknown_figures_are_dashes(self) -> None:
        row = self.listing(documents.client("aa:bb:cc:dd:ee:ff"))[-1]
        self.assertEqual(row.split()[:6], ["-", "aa:bb:cc:dd:ee:ff", "-", "-", "-", "-"])


class PasswordPromptTests(unittest.TestCase):
    def test_interactive_prompt_asks_twice(self) -> None:
        with (
            mock.patch("sys.stdin", mock.Mock(isatty=lambda: True)),
            mock.patch.object(getpass, "getpass", side_effect=["s3cret-pass", "s3cret-pass"]),
        ):
            self.assertEqual(config_cmd.read_password_stdin(), "s3cret-pass")

    def test_interactive_mismatch(self) -> None:
        with (
            mock.patch("sys.stdin", mock.Mock(isatty=lambda: True)),
            mock.patch.object(getpass, "getpass", side_effect=["one-password", "another-one"]),
        ):
            with self.assertRaises(UsageError):
                config_cmd.read_password_stdin()

    def test_piped_input(self) -> None:
        with mock.patch("sys.stdin", io.StringIO("from-a-pipe\r\n")):
            self.assertEqual(config_cmd.read_password_stdin(), "from-a-pipe")

    def test_the_prompt_names_the_password_it_is_for(self) -> None:
        isolate_paths(self)
        for command, prompt in (
            (["config", "--password-stdin"], "New hotspot password: "),
            (["guest", "on", "--password-stdin"], "New guest network password: "),
            (["people", "add", "Mia", "--password-stdin"], "New password for Mia: "),
            (["phone", "password", "--password-stdin"], "New password for the page for phones: "),
        ):
            with (
                self.subTest(prompt=prompt),
                mock.patch("os.geteuid", return_value=0),
                mock.patch("sys.stdin", mock.Mock(isatty=lambda: True)),
                mock.patch.object(getpass, "getpass", side_effect=KeyboardInterrupt) as ask,
                contextlib.redirect_stderr(io.StringIO()),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                cli.main(command)
                ask.assert_called_once_with(prompt)


class ApplySettingsTests(unittest.TestCase):
    def test_empty_active_profile_is_a_usage_error(self) -> None:
        isolate_paths(self)
        with self.assertRaisesRegex(UsageError, "needs a profile name"):
            config_cmd.apply_settings({"active_profile": None})


class RestartHintTests(unittest.TestCase):
    def changed(self, key: str, value: str) -> bool:
        before = model.normalize({})
        after = copy.deepcopy(before)
        model.set_field(after, key, value)
        return bool(config_cmd._waiting(before, after) - hotspot.NETWORK_KEYS)

    def test_what_the_watcher_reads_needs_no_restart(self) -> None:
        # A restart would even lose the devices' counts.
        for key, value in (
            ("idle_stop", "30"),
            ("data_cap", "2GB"),
            ("total_cap", "2GB"),
            ("total_cap_action", "stop"),
            ("data_cap_period", "daily"),
            ("paused_macs", "aa:bb:cc:dd:ee:ff"),
            ("client_downtime", "aa:bb:cc:dd:ee:ff=21:00-07:00"),
            ("client_screen_time", "aa:bb:cc:dd:ee:ff=2h"),
            ("client_caps", "aa:bb:cc:dd:ee:ff=1GB"),
        ):
            self.assertFalse(self.changed(key, value), key)

    def test_the_radio_needs_a_restart(self) -> None:
        self.assertTrue(self.changed("band", "a"))
        self.assertTrue(self.changed("isolate", "yes"))
        self.assertFalse(self.changed("ssid", "New"))

    def report(self, watcher: bool) -> str:
        """What setting data_cap says, with a hotspot running on systemd, watched or not."""
        config = model.normalize({})
        model.set_field(config, "data_cap", "2GB")
        with (
            mock.patch.object(config_cmd, "guard") as guard,
            mock.patch.object(hotspot, "current", return_value=make_state()),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            mock.patch("sys.stderr", new=out),
        ):
            guard.available.return_value = True
            guard.active.return_value = watcher
            guard.service_watches.return_value = False
            config_cmd._report(config, {"data_cap": "2GB"}, [])
        return out.getvalue()

    def test_a_devices_cap_says_when_nothing_watches(self) -> None:
        isolate_paths(self)
        with (
            mock.patch.object(config_cmd, "guard") as guard,
            mock.patch.object(hotspot, "require_root"),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            mock.patch("sys.stderr", new=out),
        ):
            guard.available.return_value = False
            clients_cmd.cmd_clients(Args(action="cap", client="aa:bb:cc:dd:ee:ff", size="500MB"))
            self.assertIn("won't follow client_caps", out.getvalue())
            out.truncate(0)
            clients_cmd.cmd_clients(Args(action="cap", client="aa:bb:cc:dd:ee:ff", size="off"))
            self.assertNotIn("won't follow", out.getvalue())  # nothing to follow

    def test_says_when_nothing_watches_the_running_hotspot(self) -> None:
        self.assertIn("won't follow data_cap", self.report(watcher=False))
        self.assertNotIn("won't follow", self.report(watcher=True))


class GuestPassSettingTests(unittest.TestCase):
    A, B = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"

    def test_unblocks_only_the_new_passes_to_come(self) -> None:
        isolate_paths(self)
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        config = model.normalize({})
        model.set_field(config, "guest_passes", f"{self.A}={later}")
        model.set_field(config, "blocked_macs", f"{self.A},{self.B}")  # A blocked early, by hand
        config_cmd._save(config, {"guest_passes": f"{self.A}={later} {self.B}=2020-01-01T00:00:00+00:00"})
        self.assertEqual(config["blocked_macs"], [self.A, self.B])  # A unchanged; B's pass is over
        config_cmd._save(config, {"guest_passes": f"{self.B}={later}"})
        self.assertEqual(config["blocked_macs"], [self.A])


class DisplayTests(unittest.TestCase):
    def test_settings_in_words(self) -> None:
        self.assertEqual(config_cmd.display("idle_stop", 30), "after 30 min with no device")
        self.assertEqual(config_cmd.display("idle_stop", 90), "after 1 h 30 min with no device")
        self.assertIsNone(config_cmd.display("idle_stop", None))
        self.assertIn("off", config_cmd.unset_text("idle_stop"))
        self.assertIn("like this computer", config_cmd.display("metered", "auto") or "")
        self.assertEqual(config_cmd.display("metered", "yes"), "yes")
        self.assertIn("midnight", config_cmd.display("data_cap_period", "daily") or "")
        self.assertIn("hotspot stops", config_cmd.display("data_cap_period", "session") or "")
        self.assertEqual(config_cmd.display("total_cap", 20_000), "20 GB for all devices together")
        self.assertIn("off", config_cmd.unset_text("total_cap"))
        self.assertIn("every device is slowed", config_cmd.display("total_cap_action", "slow") or "")
        self.assertIn("the hotspot stops", config_cmd.display("total_cap_action", "stop") or "")
        caps = {"aa:bb:cc:dd:ee:ff": 1500, "11:22:33:44:55:66": 0}
        self.assertEqual(
            config_cmd.display("client_caps", caps), "aa:bb:cc:dd:ee:ff: 1.5 GB, 11:22:33:44:55:66: no cap"
        )
        self.assertEqual(config_cmd.unset_text("client_caps"), "(none)")
        self.assertEqual(
            config_cmd.display("client_downtime", {"aa:bb:cc:dd:ee:ff": "21:00-07:00 daily"}),
            "aa:bb:cc:dd:ee:ff: no internet 21:00-07:00 daily",
        )
        self.assertEqual(
            config_cmd.display("client_blocked_sites", {"aa:bb:cc:dd:ee:ff": ["tiktok", "a.com"]}),
            "aa:bb:cc:dd:ee:ff: TikTok + a.com",
        )
        self.assertEqual(config_cmd.display("blocked_sites", ["tiktok", "a.com"]), "TikTok, a.com")
        self.assertEqual(config_cmd.display("block_ads", False), "no")
        self.assertEqual(
            config_cmd.display("client_addresses", {"aa:bb:cc:dd:ee:ff": 50}),
            "aa:bb:cc:dd:ee:ff: address ending in .50",
        )
        self.assertEqual(
            config_cmd.display("port_forwards", {"80/tcp": "aa:bb:cc:dd:ee:ff/8080"}),
            "80/tcp: to aa:bb:cc:dd:ee:ff port 8080",
        )
        self.assertEqual(
            config_cmd.display("client_screen_time", {"aa:bb:cc:dd:ee:ff": 90}), "aa:bb:cc:dd:ee:ff: 1 h 30 min a day"
        )


STUBBORN = """#!{python}
import os, signal, sys, time
pid = os.fork()
if pid:
    open(sys.argv[1], "w").write(str(pid))
    sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a daemon that won't exit politely
os.setsid()
for fd in (0, 1, 2):
    os.close(fd)
time.sleep(60)
"""


def _dead(pid: int) -> bool:
    """Exited or a zombie: in containers without an init, nothing reaps killed orphans."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state in ("Z", "X")


class SupervisorEscalationTests(unittest.TestCase):
    def test_sigkill_after_ignored_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "stubborn"
            exe.write_text(STUBBORN.format(python=sys.executable))
            exe.chmod(0o755)
            pidfile = Path(td) / "pid"
            d = supervisor.Daemon("stubborn", [], [str(exe), str(pidfile)], pidfile)
            sup = supervisor.PidfileSupervisor()
            sup.start(d)
            for _ in range(50):
                if sup.running(d):
                    break
                time.sleep(0.05)
            pid = int(pidfile.read_text())
            started = time.monotonic()
            sup.stop(d)
            self.assertLess(time.monotonic() - started, 10)
            time.sleep(0.2)
            self.assertFalse(sup.running(d))
            self.assertTrue(_dead(pid))


class InterfaceTests(unittest.TestCase):
    def test_type_ap_without_ssid_is_not_broadcasting(self) -> None:
        # Real iwlwifi: a vif created with `type __ap` is "type AP" before anything runs on it.
        FakeShell().on("iw", "dev", "wlo1_ap", "info", stdout="Interface wlo1_ap\n\ttype AP\n").install(self)
        self.assertFalse(iface.is_broadcasting("wlo1_ap"))

    def test_broadcasting_needs_ssid_and_ap_type(self) -> None:
        FakeShell().on(
            "iw", "dev", "wlo1_ap", "info", stdout="Interface wlo1_ap\n\tifindex 9\n\tssid Cafe\n\ttype AP\n"
        ).install(self)
        self.assertTrue(iface.is_broadcasting("wlo1_ap"))

    def test_wait_for_broadcast(self) -> None:
        answers = iter([False, False, True])
        with (
            mock.patch.object(iface, "is_broadcasting", side_effect=lambda _n: next(answers)),
            mock.patch.object(time, "sleep"),
        ):
            self.assertTrue(iface.wait_for_broadcast("wlo1_ap", timeout=5))
        with mock.patch.object(iface, "is_broadcasting", return_value=False):
            self.assertFalse(iface.wait_for_broadcast("wlo1_ap", timeout=0.01))

    def test_nm_wait_until_available(self) -> None:
        from twinfi_cli.net import nm

        states = iter(["10 (unmanaged)", "20 (unavailable)", "30 (disconnected)"])
        FakeShell().on("nmcli", fn=lambda argv: shell.Result(argv, 0, next(states), "")).install(self)
        with mock.patch.object(time, "sleep"):
            self.assertTrue(nm.wait_until_available("wlo1_ap", timeout=5))
        FakeShell().on("nmcli", stdout="").install(self)
        self.assertFalse(nm.wait_until_available("wlo1_ap", timeout=0.01))

    def test_hostapd_wait_enabled(self) -> None:
        from twinfi_cli.net import hostapd

        self.assertEqual(hostapd.parse_state("phy=phy0\nstate=ENABLED\nfreq=2462"), "ENABLED")
        self.assertIsNone(hostapd.parse_state("Failed to connect to hostapd"))
        sh = FakeShell().on("hostapd_cli", stdout="state=DISABLED").install(self)
        self.assertFalse(hostapd.wait_enabled("wlo1_ap", timeout=0.01))
        sh.on("hostapd_cli", stdout="state=ENABLED")
        self.assertTrue(hostapd.wait_enabled("wlo1_ap", timeout=0.01))

    def test_create_replaces_leftover_and_warns_on_mac_failure(self) -> None:
        root = isolate_paths(self)
        (root / "sys/class/net/wlo1_ap").mkdir(parents=True)
        sh = FakeShell().on("ip", "link", "set", "wlo1_ap", "address", rc=2, stderr="busy").install(self)
        with self.assertLogs("twinfi_cli.net.iface", "WARNING") as logs:
            name, mac = iface.create_virtual_ap("wlo1")
        self.assertEqual(name, "wlo1_ap")
        self.assertTrue(mac.startswith("02:"))
        self.assertTrue(sh.called("iw", "dev", "wlo1_ap", "del"))
        self.assertIn("separate MAC", logs.output[0])


HOOK = Path(__file__).resolve().parents[2] / "twinfi_cli" / "data" / "twinfi-sleep"


class ResumeMarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_marker_is_read_once(self) -> None:
        from twinfi_cli.core import paths

        self.assertIsNone(hotspot_cmd._resume_marker())
        paths.RESUME_MARKER.parent.mkdir(parents=True, exist_ok=True)
        paths.RESUME_MARKER.write_text('{"method": "nmcli"}\n')
        self.assertEqual(hotspot_cmd._resume_marker(), {"method": "nmcli"})
        self.assertFalse(paths.RESUME_MARKER.exists())
        for old in ("", "[1]"):  # an empty marker from an older hook, or junk: the profile's settings
            paths.RESUME_MARKER.write_text(old)
            self.assertEqual(hotspot_cmd._resume_marker(), {})


class SleepHookTests(unittest.TestCase):
    """The systemd/pm-utils sleep hook, run with fake twinfi/systemctl/systemd-run."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls.log"
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        for name in ("twinfi", "systemctl", "systemd-run"):
            tool = self.bin / name
            tool.write_text(
                f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n'
                f'case "{name} $*" in\n'
                f'  "systemctl is-active --quiet twinfi.service") exit ${{SERVICE_ACTIVE:-1}} ;;\n'
                f'  "systemctl is-active --quiet twinfi-watch.service") exit ${{WATCHER_ACTIVE:-1}} ;;\n'
                f'  "twinfi status --check") exit ${{HOTSPOT_UP:-3}} ;;\n'
                f'  "twinfi stop --for-resume") echo \'{{"method": "p2p"}}\' > "$TWINFI_RUN_DIR/resume-pending" ;;\n'
                "esac\nexit 0\n"
            )
            tool.chmod(0o755)

    def hook(self, *args: str, **env: str) -> List[str]:
        full_env = {"PATH": f"{self.bin}:/usr/bin:/bin", "TWINFI_RUN_DIR": str(self.run_dir), **env}
        result = subprocess.run(["sh", str(HOOK), *args], env=full_env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_does_nothing_when_the_service_manages_the_hotspot(self) -> None:
        calls = self.hook("pre", "suspend", SERVICE_ACTIVE="0", HOTSPOT_UP="0")
        self.assertEqual(calls, ["systemctl is-active --quiet twinfi.service"])

    def test_does_nothing_when_the_watcher_manages_the_hotspot(self) -> None:
        # The watcher restarts it after resume with the options it was started with.
        for phase in ("pre", "post"):
            calls = self.hook(phase, "suspend", WATCHER_ACTIVE="0", HOTSPOT_UP="0")
            self.assertFalse(any(c.startswith("twinfi") for c in calls), calls)
        self.assertFalse((self.run_dir / "resume-pending").exists())

    def test_stops_before_sleep_and_restarts_after(self) -> None:
        calls = self.hook("pre", "suspend", HOTSPOT_UP="0")
        self.assertIn("twinfi stop --for-resume", calls)
        # The start options travel in the marker; `start --resume` reads and removes it.
        self.assertIn('"method": "p2p"', (self.run_dir / "resume-pending").read_text())
        calls = self.hook("post", "suspend")
        self.assertIn("systemd-run --no-block --collect --unit=twinfi-resume", calls[-1])
        self.assertIn("start --resume --wait-sta 30", calls[-1])

    def test_nothing_to_do_when_hotspot_was_off(self) -> None:
        self.assertNotIn("twinfi stop --for-resume", self.hook("pre", "suspend"))
        self.assertFalse(any("start" in c for c in self.hook("post", "suspend")))

    def test_pm_utils_arguments_and_unknown_ones(self) -> None:
        self.assertIn("twinfi stop --for-resume", self.hook("suspend", HOTSPOT_UP="0"))
        self.assertTrue(any("start" in c for c in self.hook("resume")))
        self.hook("bogus")  # must exit 0 without breaking the sleep sequence


if __name__ == "__main__":
    unittest.main()
