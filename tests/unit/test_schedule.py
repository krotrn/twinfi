"""The hotspot schedule: systemd timers that start and stop it every day."""

import io
import json
import time
import unittest
import unittest.mock as mock
from datetime import datetime
from typing import List, Optional

from tests.support import FakeShell, isolate_paths
from tests.unit.service_helpers import make_state
from twinfi_cli.cmd import hotspot as hotspot_cmd
from twinfi_cli.cmd import schedule as schedule_cmd
from twinfi_cli.cmd.args import Args
from twinfi_cli.config import window
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import TwinfiError, UsageError
from twinfi_cli.services import hotspot, schedule
from twinfi_cli.services.lifecycle import StartRefused, StopRequested

# 2026-01-02 is a Friday.
FRI, SAT, MON, TUE = 2, 3, 5, 6


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute)


class ParseTests(unittest.TestCase):
    def test_a_window_and_days(self) -> None:
        self.assertEqual(window.parse("8:00-23:30", "Weekdays"), window.Schedule("08:00", "23:30", "mon-fri"))
        self.assertEqual(window.parse("22:00-06:00", None).days, "daily")  # overnight is fine
        self.assertEqual(window.parse("07:00-09:00", "weekends").days, "sat,sun")
        self.assertEqual(window.parse("07:00-09:00", "Mon, wed-fri").days, "mon,wed-fri")

    def test_bad_ones(self) -> None:
        for times in ("08:00", "25:00-01:00", "24:00-06:00", "08:00-08:00", "8-23", "08:60-09:00", ""):
            with self.assertRaises(UsageError, msg=times):
                window.parse(times, None)
        for days in ("funday", "mon-", "", "mon-fri-sat", "fri-mon"):  # a range goes forward in the week
            with self.assertRaises(UsageError, msg=days):
                window.parse("08:00-23:00", days)

    def test_the_last_minute_of_the_day_and_of_an_hour(self) -> None:
        self.assertEqual(window.parse("07:59-23:59", None), window.Schedule("07:59", "23:59", "daily"))

    def test_a_window_without_an_off_time_says_how_to_write_one(self) -> None:
        with self.assertRaisesRegex(UsageError, "ON-OFF"):
            window.parse("08:00", None)

    def test_text(self) -> None:
        self.assertEqual(str(window.Schedule("08:00", "23:00", "mon-fri")), "08:00-23:00 mon-fri")


class WindowTests(unittest.TestCase):
    def test_a_day_window(self) -> None:
        daily = window.Schedule("08:00", "23:00", "daily")
        for when, inside in (
            (at(FRI, 7, 59), False),
            (at(FRI, 8), True),
            (at(FRI, 22, 59), True),
            (at(FRI, 23), False),
        ):
            self.assertEqual(daily.covers(when), inside, when)
        weekdays = window.Schedule("08:00", "23:00", "mon-fri")
        self.assertTrue(weekdays.covers(at(FRI, 12)))
        self.assertFalse(weekdays.covers(at(SAT, 12)))

    def test_overnight_belongs_to_the_day_it_began(self) -> None:
        nights = window.Schedule("22:00", "06:00", "mon-fri")
        self.assertTrue(nights.covers(at(FRI, 23)))
        self.assertTrue(nights.covers(at(SAT, 5)))  # Friday's night
        self.assertFalse(nights.covers(at(SAT, 23)))
        self.assertFalse(nights.covers(at(MON, 5)))  # Sunday's night: not scheduled
        self.assertTrue(nights.covers(at(MON, 22)))
        self.assertTrue(nights.covers(at(TUE, 5)))  # Monday's night, the week's first
        self.assertFalse(nights.covers(at(SAT, 6)))  # the off time ends it
        self.assertFalse(nights.covers(at(SAT, 12)))  # Saturday's day isn't Friday's night

    def test_calendars(self) -> None:
        self.assertEqual(window.Schedule("08:00", "23:00", "daily").calendars(), ("*-*-* 08:00:00", "*-*-* 23:00:00"))
        self.assertEqual(
            window.Schedule("08:00", "23:00", "mon,wed-fri").calendars(),
            ("Mon,Wed,Thu,Fri *-*-* 08:00:00", "Mon,Wed,Thu,Fri *-*-* 23:00:00"),
        )
        # Overnight, the stop is the morning after.
        self.assertEqual(
            window.Schedule("22:00", "06:00", "fri-sun").calendars(),
            ("Fri,Sat,Sun *-*-* 22:00:00", "Mon,Sat,Sun *-*-* 06:00:00"),
        )


class UnitTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.shell = FakeShell(["systemctl"]).install(self)

    def unit(self, name: str) -> str:
        return (paths.SYSTEMD_UNIT_DIR / name).read_text()

    def test_nixos_takes_no_timers_from_twinfi(self) -> None:
        paths.NIXOS.touch()
        with self.assertRaises(TwinfiError) as raised:
            schedule.install(window.Schedule("08:00", "23:00", "daily"), "/run/current-system/sw/bin/twinfi")
        self.assertIn("startAt", " ".join(raised.exception.hints))
        self.assertFalse(paths.SYSTEMD_UNIT_DIR.exists())
        self.assertEqual(self.shell.calls, [])

    def test_units(self) -> None:
        units = schedule.units(window.Schedule("08:00", "23:00", "mon-fri"), "/opt/bin/twinfi")
        self.assertEqual(sorted(units), ["twinfi-off.timer", "twinfi-on.timer", "twinfi-schedule.service"])
        self.assertIn("ExecStart=/opt/bin/twinfi schedule apply\n", units["twinfi-schedule.service"])
        # A failed start is tried again by `schedule apply`: systemd before 244 refuses Restart= on oneshot.
        self.assertNotIn("Restart", units["twinfi-schedule.service"])
        for name, calendar in (("twinfi-on.timer", "08:00:00"), ("twinfi-off.timer", "23:00:00")):
            self.assertIn(f"OnCalendar=Mon,Tue,Wed,Thu,Fri *-*-* {calendar}\n", units[name])
            self.assertIn("Unit=twinfi-schedule.service\n", units[name])
            self.assertIn("Persistent=true\n", units[name])  # one missed while off runs at boot
        self.assertIn("OnBootSec=", units["twinfi-off.timer"])  # and after a boot the window is applied

    def test_the_unit_files(self) -> None:
        # Exactly: a wrong word in a unit and systemd ignores it, or the timer never fires.
        units = schedule.units(window.Schedule("22:00", "06:00", "fri"), "/opt/bin/twinfi")
        self.assertEqual(
            units["twinfi-schedule.service"],
            "[Unit]\nDescription=twinfi: start or stop the hotspot on schedule\nAfter=NetworkManager.service\n\n"
            "[Service]\nType=oneshot\nExecStart=/opt/bin/twinfi schedule apply\n",
        )
        self.assertEqual(
            units["twinfi-on.timer"],
            "# twinfi schedule: 22:00-06:00 fri\n[Unit]\nDescription=twinfi: start the hotspot on schedule\n\n"
            "[Timer]\nOnCalendar=Fri *-*-* 22:00:00\nPersistent=true\nAccuracySec=1s\nUnit=twinfi-schedule.service\n\n"
            "[Install]\nWantedBy=timers.target\n",
        )
        self.assertEqual(
            units["twinfi-off.timer"],
            "# twinfi schedule: 22:00-06:00 fri\n[Unit]\nDescription=twinfi: stop the hotspot on schedule\n\n"
            "[Timer]\nOnCalendar=Sat *-*-* 06:00:00\nOnBootSec=2min\nPersistent=true\nAccuracySec=1s\n"
            "Unit=twinfi-schedule.service\n\n[Install]\nWantedBy=timers.target\n",
        )

    def test_install_and_remove(self) -> None:
        wanted = window.Schedule("08:00", "23:00", "mon-fri")
        schedule.install(wanted, "/usr/bin/twinfi")
        self.assertEqual(schedule.current(), wanted)
        self.assertIn(["systemctl", "daemon-reload"], self.shell.calls)
        self.assertIn(["systemctl", "enable", "--now", "twinfi-on.timer", "twinfi-off.timer"], self.shell.calls)
        self.assertTrue(schedule.remove())
        for timer in schedule.TIMERS:
            self.assertIn(["systemctl", "disable", "--now", timer], self.shell.calls)
        self.assertIn(["systemctl", "stop", "twinfi-schedule.service"], self.shell.calls)  # a retry pending
        self.assertFalse((paths.SYSTEMD_UNIT_DIR / "twinfi-on.timer").exists())
        self.assertIsNone(schedule.current())
        self.assertEqual(self.shell.calls[-1], ["systemctl", "daemon-reload"])  # systemd forgets the units
        self.assertIs(schedule.remove(), False)  # nothing left

    def test_a_new_schedule_replaces_the_old_one(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        self.shell.calls.clear()
        wanted = window.Schedule("09:00", "17:00", "mon-fri")
        schedule.install(wanted, "/usr/bin/twinfi")
        self.assertEqual(schedule.current(), wanted)
        # The old timers are stopped first: systemd keeps a running timer's time until then.
        calls = [" ".join(call) for call in self.shell.calls]
        self.assertLess(
            calls.index("systemctl disable --now twinfi-on.timer"),
            calls.index("systemctl enable --now twinfi-on.timer twinfi-off.timer"),
        )
        for name in ("twinfi-on.timer", "twinfi-off.timer", "twinfi-schedule.service"):
            self.assertEqual((paths.SYSTEMD_UNIT_DIR / name).stat().st_mode & 0o777, 0o644)  # as systemd's own

    def test_removing_quietly_when_all_goes_well(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            schedule.remove()
        self.assertEqual(err.getvalue(), "")

    def test_one_timer_gone_still_stops_the_other(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        (paths.SYSTEMD_UNIT_DIR / "twinfi-off.timer").unlink()
        self.assertTrue(schedule.remove())
        self.assertIn(["systemctl", "disable", "--now", "twinfi-on.timer"], self.shell.calls)
        self.assertNotIn(["systemctl", "disable", "--now", "twinfi-off.timer"], self.shell.calls)  # not there

    def test_a_failed_disable_still_removes_the_files(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        self.shell.on("systemctl", "disable", rc=1, stderr="System has not been booted with systemd")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(schedule.remove())  # uninstall goes on
        self.assertIn("twinfi-on.timer", err.getvalue())
        self.assertEqual(list(paths.SYSTEMD_UNIT_DIR.iterdir()), [])

    def test_waits_for_a_start_under_way(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        states = iter(["activating\n", "activating\n", "inactive\n"])
        self.shell.on("systemctl", "is-active", fn=lambda argv: shell.Result(argv, 3, next(states), ""))
        with mock.patch.object(time, "sleep") as sleep:
            schedule.remove()
        self.assertEqual(sleep.call_count, 2)  # never killed halfway: it would leave the hotspot half set up
        calls = [" ".join(call) for call in self.shell.calls]
        self.assertLess(
            calls.index("systemctl is-active twinfi-schedule.service"),
            calls.index("systemctl stop twinfi-schedule.service"),
        )

    def test_waits_while_the_service_is_in_any_running_state(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        states = iter(["active\n", "deactivating\n", "reloading\n", "activating\n", "failed\n"])
        self.shell.on("systemctl", "is-active", fn=lambda argv: shell.Result(argv, 3, next(states), ""))
        with mock.patch.object(time, "sleep") as sleep:
            schedule.remove()
        self.assertEqual(sleep.call_count, 4)

    def test_waits_two_minutes_at_most_checking_every_second(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        self.shell.on("systemctl", "is-active", stdout="activating\n")  # a start that hangs
        clock = [1000.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        with (
            mock.patch.object(time, "monotonic", lambda: clock[0]),
            mock.patch.object(time, "sleep", side_effect=sleep),
        ):
            schedule.remove()
        self.assertEqual(clock[0] - 1000.0, schedule.APPLY_WAIT_SECONDS)
        self.assertEqual(len(self.shell.matching("systemctl", "is-active")), 120)
        self.assertFalse((paths.SYSTEMD_UNIT_DIR / "twinfi-schedule.service").exists())  # removed all the same

    def test_a_failed_install_leaves_nothing(self) -> None:
        self.shell.on("systemctl", "enable", rc=1, stderr="Failed")
        with self.assertRaises(TwinfiError):
            schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        self.assertIsNone(schedule.current())
        self.assertEqual(list(paths.SYSTEMD_UNIT_DIR.iterdir()), [])

    def test_a_timer_that_is_not_text_is_none(self) -> None:
        # `twinfi status` reads it too: it mustn't fail over a damaged file.
        paths.SYSTEMD_UNIT_DIR.mkdir(parents=True, exist_ok=True)
        (paths.SYSTEMD_UNIT_DIR / schedule.TIMERS[0]).write_bytes(b"# twinfi schedule: 08:00-23:00 daily \xff\n")
        self.assertIsNone(schedule.info())

    def test_unreadable_is_none(self) -> None:
        paths.SYSTEMD_UNIT_DIR.mkdir(parents=True, exist_ok=True)
        (paths.SYSTEMD_UNIT_DIR / "twinfi-on.timer").write_text("[Timer]\nOnCalendar=daily\n")
        self.assertIsNone(schedule.current())


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.shell = FakeShell(["systemctl"]).install(self)
        mock.patch.object(schedule_cmd, "detect_init", return_value="systemd").start()
        mock.patch.object(hotspot, "require_root").start()
        self.addCleanup(mock.patch.stopall)
        self.said = ""  # what the last apply() printed

    def run_cmd(self, code: int = 0, **given: object) -> str:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new=out):
            self.assertEqual(schedule_cmd.cmd_schedule(Args(**given)), code)  # type: ignore[arg-type]
        return out.getvalue()

    def test_set_show_and_clear(self) -> None:
        self.assertIn("No schedule", self.run_cmd())
        self.assertIn("08:00", self.run_cmd(window="08:00-23:00", days="weekdays"))
        self.assertTrue(self.shell.called("systemctl", "start", "--no-block", "twinfi-schedule.service"))  # now
        self.assertEqual(json.loads(self.run_cmd(json=True)), {"on": "08:00", "off": "23:00", "days": "mon-fri"})
        self.assertIn("08:00-23:00 mon-fri", self.run_cmd())
        self.run_cmd(window="off")
        self.assertIsNone(json.loads(self.run_cmd(json=True)))

    def test_off_without_a_schedule_says_so(self) -> None:
        out = self.run_cmd(window="off")
        self.assertIn("There was no schedule.", out)
        self.assertNotIn("Removed", out)  # no claim that something was removed
        self.assertFalse(self.shell.called("systemctl", "disable"))

    def test_what_it_says(self) -> None:
        self.assertIn(
            "starts at 08:00 and stops at 23:00, on mon-fri.", self.run_cmd(window="08:00-23:00", days="weekdays")
        )
        self.assertIn("(starts at 08:00, stops at 23:00, on mon-fri)", self.run_cmd())
        self.assertIn("stops at 06:00, every day.", self.run_cmd(window="22:00-06:00"))
        self.assertIn("Removed the schedule", self.run_cmd(window="off"))
        self.assertIn("There was no schedule", self.run_cmd(window="off"))

    def test_only_showing_it_needs_no_root(self) -> None:
        require_root = mock.patch.object(hotspot, "require_root", side_effect=TwinfiError("Run it with sudo.")).start()
        self.run_cmd()
        self.run_cmd(json=True)
        require_root.assert_not_called()
        for wanted in ("08:00-23:00", "off", "apply"):
            with self.assertRaisesRegex(TwinfiError, "sudo", msg=wanted):
                self.run_cmd(window=wanted)

    def test_needs_systemd(self) -> None:
        with mock.patch.object(schedule_cmd, "detect_init", return_value="openrc"):
            with self.assertRaises(TwinfiError):
                schedule_cmd.cmd_schedule(Args(window="08:00-23:00"))

    def apply(
        self,
        when: datetime,
        running: bool,
        starts: Optional[List[object]] = None,
        stops: Optional[List[object]] = None,
        code: int = 0,
    ) -> mock.Mock:
        """``schedule apply`` at ``when`` with 08:00-23:00 daily; the start and stop mocks (and the
        waits between tries, as ``moves.sleep``). ``starts``: what each start returns or raises."""
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        moves = mock.Mock()
        moves.start.return_value = moves.stop.return_value = 0
        if starts is not None:
            moves.start.side_effect = starts
        if stops is not None:
            moves.stop.side_effect = stops
        with (
            mock.patch.object(time, "sleep", moves.sleep),
            mock.patch.object(schedule, "now", return_value=when),
            mock.patch.object(hotspot, "current", return_value=make_state() if running else None),
            mock.patch.object(hotspot_cmd, "cmd_start", moves.start),
            mock.patch.object(hotspot_cmd, "cmd_stop", moves.stop),
        ):
            self.said = self.run_cmd(code, window="apply")
        return moves

    def test_apply_brings_the_hotspot_in_line(self) -> None:
        start = self.apply(at(FRI, 9), running=False).start
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0].wait_sta, schedule_cmd.START_WAIT)  # the WiFi may be coming up
        self.apply(at(FRI, 23, 30), running=True).stop.assert_called_once()
        for when, running in ((at(FRI, 9), True), (at(FRI, 23, 30), False)):
            moves = self.apply(when, running)
            moves.start.assert_not_called()  # already as it should be: nothing fails
            moves.stop.assert_not_called()

    def test_a_started_hotspot_is_left_to_run(self) -> None:
        # No stop request is left behind: the watcher would take it as `twinfi stop`.
        self.apply(at(FRI, 9), running=False)
        self.assertFalse(paths.STOP_REQUEST.exists())

    def test_a_failed_start_is_tried_again(self) -> None:
        moves = self.apply(at(FRI, 9), running=False, starts=[TwinfiError("no WiFi yet"), 1, 0])
        self.assertEqual(moves.start.call_count, 3)
        waited = sum(call.args[0] for call in moves.sleep.call_args_list)
        self.assertEqual(waited, 2 * schedule_cmd.RETRY_SECONDS)  # a minute between tries, in short steps

    def test_a_start_refused_for_lost_settings_is_not_tried_again(self) -> None:
        with self.assertRaises(StartRefused):
            self.apply(at(FRI, 9), running=False, starts=[StartRefused("no settings"), 0])

    def test_any_failure_is_tried_again(self) -> None:
        moves = self.apply(at(FRI, 9), running=False, starts=[OSError("the card went away"), 0])
        self.assertEqual(moves.start.call_count, 2)

    def test_a_failed_stop_is_tried_again(self) -> None:
        moves = self.apply(at(FRI, 23, 30), running=True, stops=[TwinfiError("the lock is busy"), 0])
        self.assertEqual(moves.stop.call_count, 2)

    def test_twinfi_stop_during_a_try_ends_the_tries(self) -> None:
        moves = self.apply(at(FRI, 9), running=False, starts=[StopRequested("stopped")])
        moves.start.assert_called_once()
        self.assertTrue(moves.start.call_args.args[0].automatic)  # gives way to `twinfi stop`

    def test_gives_up_after_a_few_tries(self) -> None:
        starts: List[object] = [TwinfiError("busy")] * schedule_cmd.TRIES
        with self.assertRaisesRegex(TwinfiError, "busy"):
            self.apply(at(FRI, 9), running=False, starts=starts)
        self.assertEqual(len(starts), schedule_cmd.TRIES)

    def test_tries_so_many_times_in_all(self) -> None:
        moves = self.apply(at(FRI, 9), running=False, starts=[1] * schedule_cmd.TRIES, code=1)
        self.assertEqual(moves.start.call_count, schedule_cmd.TRIES)  # and its failure is the run's
        moves = self.apply(at(FRI, 9), running=False, starts=[TwinfiError("busy")] * (schedule_cmd.TRIES - 1) + [0])
        self.assertEqual(moves.start.call_count, schedule_cmd.TRIES)  # the last try can still work

    def test_says_why_it_tries_again(self) -> None:
        output = self.output_of(
            at(FRI, 9), starts=[TwinfiError("no WiFi yet"), OSError("the card went away")] + [OSError(), 1, 0]
        )
        self.assertIn("Starting the hotspot: the schedule (08:00-23:00 daily) has it on now.", output)
        self.assertIn("The scheduled start failed (no WiFi yet); trying again in 60 s.", output)
        self.assertIn("(the card went away)", output)
        self.assertIn("(OSError)", output)  # an error without a message is named
        self.assertIn("(the start didn't work)", output)
        stopping = self.output_of(at(FRI, 23, 30), running=True, stops=[1, 0])
        self.assertIn("Stopping the hotspot: the schedule (08:00-23:00 daily) has it off now.", stopping)
        self.assertIn("The scheduled stop failed (the stop didn't work)", stopping)

    def output_of(
        self,
        when: datetime,
        running: bool = False,
        starts: Optional[List[object]] = None,
        stops: Optional[List[object]] = None,
    ) -> str:
        self.apply(when, running, starts, stops)
        return self.said

    def test_an_earlier_stop_doesnt_end_the_tries(self) -> None:
        paths.RUN_DIR.mkdir(parents=True)
        paths.STOP_REQUEST.write_text("")  # last night's scheduled stop
        moves = self.apply(at(FRI, 9), running=False, starts=[TwinfiError("the lock is busy"), 0])
        self.assertEqual(moves.start.call_count, 2)

    def test_removing_the_schedule_ends_the_tries(self) -> None:
        def removed(_seconds: float) -> None:
            for timer in schedule.TIMERS:  # `twinfi schedule off` while it waited
                (paths.SYSTEMD_UNIT_DIR / timer).unlink(missing_ok=True)

        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep", side_effect=removed) as sleep,
            mock.patch.object(schedule, "now", return_value=at(FRI, 9)),
            mock.patch.object(hotspot, "current", return_value=None),
            mock.patch.object(hotspot_cmd, "cmd_start", side_effect=TwinfiError("busy")) as start,
        ):
            self.run_cmd(window="apply")
        start.assert_called_once()
        sleep.assert_called_once()  # at once, not after the whole minute

    def test_a_start_after_the_window_stops_again(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        st = make_state()
        with (
            mock.patch.object(time, "sleep"),
            mock.patch.object(schedule, "now", side_effect=[at(FRI, 22, 59), at(FRI, 23, 1), at(FRI, 23, 1)]),
            mock.patch.object(hotspot, "current", side_effect=[None, st, st]),
            mock.patch.object(hotspot_cmd, "cmd_start", return_value=0),
            mock.patch.object(hotspot_cmd, "cmd_stop", return_value=0) as stop,
        ):
            self.run_cmd(window="apply")  # the off timer, at 23:00, found it still starting
        stop.assert_called_once()

    def test_the_off_time_during_the_tries_stops_all_the_same(self) -> None:
        clock = [at(FRI, 22, 59)]

        def later(_seconds: float) -> None:
            clock[0] = at(FRI, 23, 1)  # the off timer's run joins this one, which is still going

        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep", side_effect=later),
            mock.patch.object(schedule, "now", side_effect=lambda: clock[0]),
            mock.patch.object(hotspot, "current", return_value=None),
            mock.patch.object(hotspot_cmd, "cmd_start", side_effect=TwinfiError("no WiFi yet")),
        ):
            self.run_cmd(window="apply")
        self.assertTrue(paths.STOP_REQUEST.exists())  # a watcher still trying gives way

    def test_removing_waits_out_a_start_and_ends_its_tries(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        seen = []
        self.shell.on("systemctl", "is-active", stdout="activating")

        def checking(_seconds: float) -> None:
            seen.append(schedule.current())  # what a waiting apply sees
            self.shell.on("systemctl", "is-active", stdout="inactive")

        with mock.patch.object(time, "sleep", side_effect=checking):
            schedule.remove()
        self.assertEqual(seen, [None])

    def test_twinfi_stop_ends_the_tries(self) -> None:
        def stopped(_seconds: float) -> None:
            paths.RUN_DIR.mkdir(parents=True, exist_ok=True)
            paths.STOP_REQUEST.write_text("")  # `twinfi stop` while it waited

        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep", side_effect=stopped),
            mock.patch.object(schedule, "now", return_value=at(FRI, 9)),
            mock.patch.object(hotspot, "current", return_value=None),
            mock.patch.object(hotspot_cmd, "cmd_start", side_effect=TwinfiError("busy")) as start,
        ):
            self.run_cmd(window="apply")
        start.assert_called_once()

    def test_a_hotspot_started_meanwhile_ends_the_tries(self) -> None:
        # Started by hand (or by the watcher) while it waited to try again: nothing left to do.
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep"),
            mock.patch.object(schedule, "now", return_value=at(FRI, 9)),
            mock.patch.object(hotspot, "current", side_effect=[None, make_state(), make_state()]),
            mock.patch.object(hotspot_cmd, "cmd_start", side_effect=TwinfiError("busy")) as start,
        ):
            self.run_cmd(window="apply")
        start.assert_called_once()

    def test_a_hotspot_stopped_meanwhile_ends_the_stops_tries(self) -> None:
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep"),
            mock.patch.object(schedule, "now", return_value=at(FRI, 23, 30)),
            mock.patch.object(hotspot, "current", side_effect=[make_state(), None]),
            mock.patch.object(hotspot_cmd, "cmd_stop", side_effect=TwinfiError("the lock is busy")) as stop,
        ):
            self.run_cmd(window="apply")
        stop.assert_called_once()

    def test_the_window_opening_again_ends_the_stops_tries(self) -> None:
        clock = [at(FRI, 7, 59)]

        def later(_seconds: float) -> None:
            clock[0] = at(FRI, 8, 0)  # the stop kept failing until the window began again

        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        with (
            mock.patch.object(time, "sleep", side_effect=later),
            mock.patch.object(schedule, "now", side_effect=lambda: clock[0]),
            mock.patch.object(hotspot, "current", return_value=make_state()),
            mock.patch.object(hotspot_cmd, "cmd_stop", side_effect=TwinfiError("the lock is busy")) as stop,
        ):
            self.run_cmd(window="apply")
        stop.assert_called_once()

    def test_outside_a_start_on_its_way_gives_way(self) -> None:
        paths.RUN_DIR.mkdir(parents=True)
        paths.RESUME_MARKER.write_text("{}\n")  # the computer slept with the hotspot on
        self.apply(at(FRI, 23, 30), running=False)
        self.assertFalse(paths.RESUME_MARKER.exists())
        self.assertTrue(paths.STOP_REQUEST.exists())  # a watcher waiting for the WiFi gives up

    def test_apply_without_a_schedule_does_nothing(self) -> None:
        with mock.patch.object(hotspot_cmd, "cmd_start") as start:
            self.assertIn("No schedule.", self.run_cmd(window="apply"))
        start.assert_not_called()
