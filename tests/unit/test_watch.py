"""The watcher: when it restarts the hotspot, and how."""

import io
import os
import shutil
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Dict, List, NoReturn, Optional, Tuple

from tests.support import isolate_paths
from tests.unit.service_helpers import IFACE, make_state, stops_after
from twinfi_cli import state as state_store
from twinfi_cli.config import model, store
from twinfi_cli.core import lock, output, paths
from twinfi_cli.core.errors import AlreadyRunning, TwinfiError
from twinfi_cli.hw import interfaces
from twinfi_cli.hw.interfaces import StaLink
from twinfi_cli.net import clients, nm, usage
from twinfi_cli.net.channels import Channel
from twinfi_cli.services import hotspot, lifecycle, live, watch
from twinfi_cli.state import HotspotState


class DecideTests(unittest.TestCase):
    def obs(self, alive: bool = True, ch: Optional[int] = 6) -> watch.Observation:
        return watch.Observation(True, alive, Channel(ch, "bg") if ch else None)

    def test_exit_when_stopped(self) -> None:
        self.assertEqual(watch.decide(None, watch.Observation(False, False, None), 0, watch.Memory()), "exit")

    def test_restart_when_down(self) -> None:
        self.assertIn("went down", watch.decide(make_state(), self.obs(alive=False), 0, watch.Memory()) or "")

    def test_follow_channel_change(self) -> None:
        self.assertIn("channel 11", watch.decide(make_state(), self.obs(ch=11), 0, watch.Memory()) or "")
        self.assertIsNone(watch.decide(make_state(), self.obs(ch=6), 0, watch.Memory()))

    def test_multichannel_radios_ignore_sta(self) -> None:
        st = make_state(same_channel_required=False)
        self.assertIsNone(watch.decide(st, self.obs(ch=11), 0, watch.Memory()))
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 100, watch.Memory()))

    def test_sta_loss_needs_grace_period(self) -> None:
        mem, st = watch.Memory(), make_state()
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 100, mem))
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 110, mem))
        self.assertIn("lost", watch.decide(st, self.obs(ch=None), 100 + watch.STA_LOST_GRACE, mem) or "")
        self.assertIsNone(mem.sta_lost_since)

    def test_reconnect_resets_grace(self) -> None:
        mem, st = watch.Memory(), make_state()
        watch.decide(st, self.obs(ch=None), 100, mem)
        watch.decide(st, self.obs(ch=6), 105, mem)
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 130, mem))

    def test_offline_start_never_cycles(self) -> None:
        st = make_state(sta_ssid_at_start=None)
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 1000, watch.Memory()))


class SpeedTrialTests(unittest.TestCase):
    """Trouble soon after a fast start is blamed on the speed settings."""

    def obs(self, alive: bool = True, ch: Optional[int] = 6, age: float = 30.0) -> watch.Observation:
        return watch.Observation(True, alive, Channel(ch, "bg") if ch else None, age)

    def test_blamed_only_when_fast_new_and_broken(self) -> None:
        fast = make_state(fast=True, sta_ssid_at_start="Home")
        self.assertTrue(watch.blames_speed(fast, self.obs(alive=False)))
        self.assertTrue(watch.blames_speed(fast, self.obs(ch=None)))
        self.assertFalse(watch.blames_speed(fast, self.obs(ch=11)))  # the router changed channel
        self.assertFalse(watch.blames_speed(fast, self.obs(alive=False, age=watch.TRIAL_SECONDS)))
        self.assertFalse(watch.blames_speed(make_state(), self.obs(alive=False)))
        self.assertFalse(watch.blames_speed(None, self.obs(alive=False)))

    def test_wifi_direct_notices_lost_wifi_only_during_the_trial(self) -> None:
        st = make_state(fast=True, same_channel_required=False, sta_ssid_at_start="Home")
        mem = watch.Memory()
        self.assertIsNone(watch.decide(st, self.obs(ch=None), 100, mem))
        self.assertIn("lost", watch.decide(st, self.obs(ch=None), 100 + watch.STA_LOST_GRACE, mem) or "")
        mem = watch.Memory()
        for now in (100, 1000):
            self.assertIsNone(watch.decide(st, self.obs(ch=None, age=watch.TRIAL_SECONDS), now, mem))
        self.assertIsNone(watch.decide(st, self.obs(ch=11), 100, watch.Memory()))  # nothing to follow

    def test_age(self) -> None:
        now = datetime.now(timezone.utc)
        self.assertAlmostEqual(watch.age(make_state(started_at=(now - timedelta(seconds=60)).isoformat())), 60, delta=5)
        self.assertEqual(watch.age(make_state(started_at="")), float("inf"))

    def restart_options(self, first: watch.Observation) -> hotspot.StartOptions:
        """The options of the restart after ``first`` was observed on a fast hotspot."""
        states = iter([make_state(fast=True), None])
        with (
            mock.patch("sys.stdout"),
            mock.patch("sys.stderr"),
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=make_state())) as start,
            mock.patch.object(hotspot, "stop"),
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(watch, "observe", side_effect=[first, watch.Observation(False, False, None)]),
            mock.patch.object(watch.Watcher, "_metered_change", return_value=None),
            mock.patch.object(watch.Watcher, "_count_usage"),
        ):
            watch.Watcher(hotspot.StartOptions(), poll=0.001).run()
        options = start.call_args_list[1][0][0]
        assert isinstance(options, hotspot.StartOptions)
        return options

    def test_restarts_at_20mhz_after_early_trouble(self) -> None:
        self.assertTrue(self.restart_options(self.obs(alive=False)).basic_radio)

    def test_restarts_fast_after_late_trouble(self) -> None:
        self.assertFalse(self.restart_options(self.obs(alive=False, age=9999)).basic_radio)


class WatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.out = mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        # The checks that read the profile and ask NetworkManager have tests of their own.
        mock.patch.object(watch.Watcher, "_metered_change", return_value=None).start()
        mock.patch.object(watch.Watcher, "_count_usage").start()
        mock.patch.object(watch, "idle_minutes", return_value=None).start()
        self.addCleanup(mock.patch.stopall)

    def test_restarts_then_exits_when_stopped_externally(self) -> None:
        states = iter([make_state(), make_state(), None])
        result = mock.Mock(state=make_state())
        with (
            mock.patch.object(hotspot, "start", return_value=result) as start,
            mock.patch.object(hotspot, "stop") as stop,
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(
                watch,
                "observe",
                side_effect=[
                    watch.Observation(True, False, None),
                    watch.Observation(True, True, None),
                    watch.Observation(False, False, None),
                ],
            ),
        ):
            code = watch.Watcher(hotspot.StartOptions(), poll=0.001).run()
        self.assertEqual(code, 0)
        self.assertEqual(start.call_count, 2)
        stop.assert_called_once()

    def test_keeps_watching_under_a_supervisor_that_would_run_it_again(self) -> None:
        # runit and OpenRC start the watcher again when it exits, which would undo every stop.
        isolate_paths(self)
        watcher = watch.Watcher(hotspot.StartOptions(wait_sta=30), poll=0.001)
        waits: List[None] = []

        def start(_opts: hotspot.StartOptions) -> mock.Mock:
            if started.call_count == 1:
                hotspot.request_stop()  # then `twinfi stop`
            elif started.call_count == 2:
                raise TwinfiError("the WiFi isn't ready")  # as after a resume: tried again
            else:
                watcher.stop_event.set()
                raise AlreadyRunning("")
            return mock.Mock(state=make_state())

        def supervised() -> bool:
            waits.append(None)
            threading.Timer(0.05, lambda: paths.STOP_REQUEST.unlink()).start()  # someone starts one
            return True

        with (
            mock.patch.object(watch, "supervised", side_effect=supervised),
            mock.patch.object(watch, "RETRY_MIN", 0.001),
            mock.patch.object(watcher, "_wait_for_wifi"),
            mock.patch.object(hotspot, "start", side_effect=start) as started,
            mock.patch.object(hotspot, "stop"),
            mock.patch.object(state_store, "load", return_value=None),
        ):
            self.assertEqual(watcher.run(), 0)
        self.assertEqual((started.call_count, len(waits)), (3, 1))
        self.assertEqual([call[0][0].automatic for call in started.call_args_list], [False, True, True])

    def test_who_would_run_it_again(self) -> None:
        for comm, expected in (("runsv\n", True), ("supervise-daemo\n", True), ("systemd\n", False)):
            with mock.patch.object(Path, "read_text", return_value=comm):
                self.assertEqual(watch.supervised(), expected)
        with mock.patch.object(Path, "read_text", side_effect=OSError):
            self.assertFalse(watch.supervised())

    def test_a_refused_restart_leaves_the_next_hotspot_alone(self) -> None:
        # `twinfi restart` took the hotspot down: the watcher gives way, and stops only the one it saw.
        with (
            mock.patch.object(
                hotspot, "start", side_effect=[mock.Mock(state=make_state()), hotspot.StopRequested("stopped")]
            ),
            mock.patch.object(hotspot, "stop") as stop,
            mock.patch.object(state_store, "load", return_value=make_state(started_at="then")),
            mock.patch.object(watch, "observe", return_value=watch.Observation(True, False, None)),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        stop.assert_called_once_with("then")

    def test_failed_stop_is_retried_instead_of_crashing(self) -> None:
        states = iter([make_state(), make_state(), None])
        with (
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=make_state())) as start,
            mock.patch.object(hotspot, "stop", side_effect=[TwinfiError("busy"), None]) as stop,
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(
                watch,
                "observe",
                side_effect=[
                    watch.Observation(True, False, None),
                    watch.Observation(True, False, None),
                    watch.Observation(False, False, None),
                ],
            ),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        self.assertEqual(stop.call_count, 2)
        self.assertEqual(start.call_count, 2)  # the first start, then the restart after the second stop

    def test_unexpected_errors_are_retried_instead_of_crashing(self) -> None:
        # A restart that hits an error twinfi doesn't expect (here a full disk) must not end
        # the watcher, or the hotspot would stay down.
        states = iter([make_state(), make_state(), None])
        started = mock.Mock(state=make_state())
        with (
            mock.patch.object(
                hotspot, "start", side_effect=[started, OSError(28, "No space left on device"), started]
            ) as start,
            mock.patch.object(hotspot, "stop", side_effect=[RuntimeError("bug"), None, None]) as stop,
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(watch, "RETRY_MIN", 0.001),
            mock.patch("traceback.print_exc"),
            mock.patch.object(
                watch,
                "observe",
                side_effect=[
                    watch.Observation(True, False, None),
                    watch.Observation(True, False, None),
                    watch.Observation(False, False, None),
                ],
            ),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        self.assertEqual(stop.call_count, 2)
        self.assertEqual(start.call_count, 3)  # first start; restart fails, is retried and works

    def test_restart_keeps_the_running_hotspots_profile(self) -> None:
        # After `twinfi profile use other`, a restart must not turn the hotspot into another network.
        states = iter([make_state(profile="home"), None])
        with (
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=make_state())) as start,
            mock.patch.object(hotspot, "stop"),
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(
                watch,
                "observe",
                side_effect=[watch.Observation(True, False, None), watch.Observation(False, False, None)],
            ),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        self.assertEqual([c.args[0].profile for c in start.call_args_list], [None, "home"])

    def test_twinfi_stop_during_a_restart_is_not_undone(self) -> None:
        # The watcher saw the hotspot down while `twinfi stop` took it apart, and restarts it;
        # the start finds the stop request and the watcher ends instead.
        starts = [mock.Mock(state=make_state()), hotspot.StopRequested("stopped")]
        with (
            mock.patch.object(hotspot, "start", side_effect=starts) as start,
            mock.patch.object(hotspot, "stop"),
            mock.patch.object(state_store, "load", return_value=make_state()),
            mock.patch.object(watch, "RETRY_MIN", 0.001),
            mock.patch.object(watch, "observe", return_value=watch.Observation(True, False, None)),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        self.assertEqual(start.call_count, 2)  # no retries
        self.assertEqual([c.args[0].automatic for c in start.call_args_list], [False, True])

    def test_twinfi_stop_ends_the_retries_of_a_failed_first_start(self) -> None:
        # At boot without WiFi the service keeps retrying; `twinfi stop` must end that.
        starts = [TwinfiError("no WiFi"), hotspot.StopRequested("stopped")]
        with (
            mock.patch.object(hotspot, "start", side_effect=starts) as start,
            mock.patch.object(hotspot, "stop"),
            mock.patch.object(watch, "RETRY_MIN", 0.001),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions()).run(), 0)
        self.assertEqual([c.args[0].automatic for c in start.call_args_list], [False, True])

    def test_waiting_for_wifi_ends_on_a_stop_request(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions(wait_sta=30))
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "stop-requested"
            marker.write_text("")
            with (
                mock.patch.object(paths, "STOP_REQUEST", marker),
                mock.patch.object(hotspot, "select_interface", return_value=IFACE),
                mock.patch.object(hotspot, "load_settings", return_value=model.normalize({})),
                mock.patch.object(interfaces, "sta_link", return_value=None),
            ):
                began = time.monotonic()
                watcher._wait_for_wifi(30.0)
            self.assertLess(time.monotonic() - began, 1)

    def test_adopts_running_hotspot_and_stops_on_signal(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions(), poll=0.001)
        with (
            mock.patch.object(hotspot, "start", side_effect=AlreadyRunning("x")),
            mock.patch.object(hotspot, "stop") as stop,
            mock.patch.object(state_store, "load", return_value=make_state()),
            mock.patch.object(
                watch,
                "observe",
                side_effect=stops_after(watcher, watch.Observation(True, True, Channel(6, "bg"))),
            ),
        ):
            self.assertEqual(watcher.run(), 0)
        stop.assert_called_once()

    def test_keep_marker_leaves_the_hotspot_up(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions(), poll=0.001)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "keep-hotspot"
            marker.write_text("")
            with (
                mock.patch.object(paths, "KEEP_MARKER", marker),
                mock.patch.object(hotspot, "start", side_effect=AlreadyRunning("x")),
                mock.patch.object(hotspot, "stop") as stop,
                mock.patch.object(state_store, "load", return_value=make_state()),
                mock.patch.object(
                    watch,
                    "observe",
                    side_effect=stops_after(watcher, watch.Observation(True, True, None)),
                ),
            ):
                self.assertEqual(watcher.run(), 0)
            stop.assert_not_called()
            self.assertFalse(marker.exists())  # used up: the next stop stops the hotspot again

    def test_retry_backoff_until_stopped(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions())
        calls = []

        def failing_start(opts: hotspot.StartOptions) -> NoReturn:
            calls.append(1)
            if len(calls) == 2:
                watcher.stop_event.set()
            raise TwinfiError("no radio", hints=["plug it in"])

        with (
            mock.patch.object(hotspot, "start", side_effect=failing_start),
            mock.patch.object(watch, "RETRY_MIN", 0.001),
        ):
            self.assertEqual(watcher.run(), 0)
        self.assertEqual(len(calls), 2)

    def test_waits_for_wifi_without_holding_the_lock(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions(wait_sta=30))
        links = iter([None, None, StaLink("Home", 2437)])
        result = mock.Mock(state=make_state())
        with (
            mock.patch.object(hotspot, "load_settings", return_value=model.normalize({})),
            mock.patch.object(hotspot, "select_interface", return_value=IFACE),
            mock.patch.object(interfaces, "sta_link", side_effect=lambda name: next(links)),
            mock.patch.object(watcher.stop_event, "wait", return_value=False) as wait,
            mock.patch.object(hotspot, "start", return_value=result) as start,
        ):
            self.assertTrue(watcher._start())
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(start.call_args[0][0].wait_sta, 0)  # the wait already happened

    def test_stop_during_wifi_wait_skips_start(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions(wait_sta=30))
        watcher.stop_event.set()
        with (
            mock.patch.object(hotspot, "load_settings", return_value=model.normalize({})),
            mock.patch.object(hotspot, "select_interface", return_value=IFACE),
            mock.patch.object(interfaces, "sta_link", return_value=None),
            mock.patch.object(hotspot, "start") as start,
        ):
            self.assertEqual(watcher.run(), 0)
        start.assert_not_called()

    def test_no_wifi_card_ends_the_wait(self) -> None:
        with (
            mock.patch.object(hotspot, "load_settings", return_value={"interface": None}),
            mock.patch.object(hotspot, "select_interface", side_effect=TwinfiError("no card")),
            mock.patch.object(interfaces, "sta_link") as link,
        ):
            watch.Watcher(hotspot.StartOptions(wait_sta=30.0))._wait_for_wifi(30.0)
        link.assert_not_called()

    def test_signal_handlers(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions())
        with mock.patch("signal.signal") as sig:
            watcher.install_signal_handlers()
        handler = sig.call_args_list[0][0][1]
        handler(15, None)
        self.assertTrue(watcher.stop_event.is_set())

    def test_observe(self) -> None:
        isolate_paths(self)
        self.assertFalse(watch.observe(None).state_present)
        with (
            mock.patch.object(interfaces, "sta_link", return_value=StaLink("x", 2462)),
            mock.patch.object(hotspot, "is_alive", side_effect=[True, False]),
        ):
            obs = watch.observe(make_state())
        state_store.save(make_state())
        with (
            mock.patch.object(interfaces, "sta_link", return_value=None),
            mock.patch.object(hotspot, "is_alive", side_effect=[False, False, False, True, False]) as alive,
        ):
            self.assertFalse(watch.observe(make_state()).alive)
            self.assertTrue(watch.observe(make_state()).alive)  # a command was restarting one of its daemons
            with lock.command_lock("test"), mock.patch.object(watch, "RECORD_LOCK_SECONDS", 0.0):
                self.assertTrue(watch.observe(make_state()).alive)  # still at it: the next look tells
        self.assertEqual(alive.call_count, 5)
        self.assertTrue(obs.alive)
        self.assertEqual(obs.sta_channel, Channel(11, "bg"))
        self.assertIsInstance(threading.Event(), type(watch.Watcher(hotspot.StartOptions()).stop_event))

    def test_a_stop_while_the_first_start_waits_for_the_wifi_holds(self) -> None:
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                isolate_paths(self)
                hotspot.request_stop()  # an earlier one doesn't hold the service's start back
                watcher = watch.Watcher(hotspot.StartOptions(wait_sta=30))

                def wait(_seconds: float, stopped: bool = stopped) -> None:
                    if stopped:
                        hotspot.request_stop()

                with (
                    mock.patch.object(watcher, "_wait_for_wifi", side_effect=wait),
                    mock.patch.object(hotspot, "start", side_effect=hotspot.StopRequested("stopped")) as start,
                ):
                    self.assertFalse(watcher._start())
                self.assertEqual(start.call_args[0][0].automatic, stopped)


class IdleStopTests(unittest.TestCase):
    def setUp(self) -> None:
        mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        mock.patch.object(watch.Watcher, "_metered_change", return_value=None).start()
        mock.patch.object(watch.Watcher, "_count_usage").start()
        self.addCleanup(mock.patch.stopall)

    def test_expires_after_the_minutes_without_a_device(self) -> None:
        mem = watch.Memory()
        self.assertFalse(watch.idle_expired(10, False, 100, mem))
        self.assertFalse(watch.idle_expired(10, False, 100 + 599, mem))
        self.assertTrue(watch.idle_expired(10, False, 100 + 600, mem))

    def test_a_device_resets_the_time(self) -> None:
        mem = watch.Memory()
        watch.idle_expired(10, False, 0, mem)
        self.assertFalse(watch.idle_expired(10, True, 500, mem))
        self.assertIsNone(mem.idle_since)
        self.assertFalse(watch.idle_expired(10, False, 700, mem))  # counts again from here
        self.assertTrue(watch.idle_expired(10, False, 1300, mem))

    def test_off_never_expires(self) -> None:
        mem = watch.Memory()
        for now in (0, 10**6):
            self.assertFalse(watch.idle_expired(None, False, now, mem))
        self.assertIsNone(mem.idle_since)

    def test_minutes_come_from_the_running_profile(self) -> None:
        isolate_paths(self)
        config = model.normalize({})
        model.create_profile(config, "cafe")
        model.use_profile(config, "cafe")
        model.set_field(config, "idle_stop", "15")
        store.save(config)
        self.assertEqual(watch.idle_minutes(make_state(profile="cafe")), 15)
        self.assertIsNone(watch.idle_minutes(make_state(profile="default")))
        self.assertEqual(watch.idle_minutes(make_state(profile="gone")), 15)  # the active one's

    def test_status_learns_when_the_hotspot_stops(self) -> None:
        isolate_paths(self)
        paths.IDLE_SINCE.parent.mkdir(parents=True)
        paths.IDLE_SINCE.write_text("2020-01-01T00:00:00+00:00\n")  # an earlier watcher's
        mem, watcher, st = watch.Memory(), watch.Watcher(hotspot.StartOptions()), make_state()
        state_store.save(st)
        with (
            mock.patch.object(watch, "idle_minutes", return_value=10),
            mock.patch.object(clients, "anyone_connected", side_effect=[True, False, False, True]),
        ):
            self.assertIsNone(watcher._idle(st, mem))
            self.assertFalse(paths.IDLE_SINCE.exists())  # a device is there
            mem.idle_checked = float("-inf")
            self.assertIsNone(watcher._idle(st, mem))
            since = state_store.load_idle_since()
            self.assertIsNotNone(since)
            mem.idle_checked = float("-inf")
            watcher._idle(st, mem)
            self.assertEqual(state_store.load_idle_since(), since)  # written once, when it began
            mem.idle_checked = float("-inf")
            watcher._idle(st, mem)
            self.assertFalse(paths.IDLE_SINCE.exists())

    def test_follows_only_its_own_hotspot(self) -> None:
        mem = watch.Memory(usage={self.PHONE: {"counted": 1, "last": 0, "seconds": None}}, idle_since=5.0)
        watch.follow_hotspot(mem, "A", None)
        self.assertIsNotNone(mem.usage)  # the first one it sees: its own
        watch.follow_hotspot(mem, "B", "B")  # its own restart: counts carry over
        self.assertIsNotNone(mem.usage)
        mem.cap_day = {"day": "2026-01-01", "base": {}}
        watch.follow_hotspot(mem, "C", "B")  # stopped and started by someone else between two looks
        self.assertIsNone(mem.cap_day)
        self.assertIsNone(mem.usage)
        self.assertIsNone(mem.idle_since)

    def test_knows_only_the_hotspots_it_started_itself(self) -> None:
        isolate_paths(self)
        watcher = watch.Watcher(hotspot.StartOptions())
        with mock.patch.object(hotspot, "start", side_effect=AlreadyRunning("up")):
            self.assertTrue(watcher._start())
        self.assertIsNone(watcher.started)  # adopted, not its own
        result = mock.Mock(state=make_state(started_at="2026-01-02T10:00:00+00:00"))
        with mock.patch.object(hotspot, "start", return_value=result):
            self.assertTrue(watcher._start())
        self.assertEqual(watcher.started, "2026-01-02T10:00:00+00:00")
        with (
            mock.patch.object(hotspot, "stop", side_effect=TwinfiError("busy")),
            mock.patch.object(hotspot, "start") as start,
        ):
            self.assertTrue(watcher._restart("down", None, watch.Observation(False, False, None)))
        start.assert_not_called()
        self.assertEqual(watcher.started, "2026-01-02T10:00:00+00:00")  # no restart happened

    PHONE = "aa:bb:cc:dd:ee:ff"

    def test_says_whether_it_noted_something_about_the_hotspot(self) -> None:
        isolate_paths(self)
        st, write = make_state(), mock.Mock()
        self.assertFalse(watch._for_hotspot(st, write))  # it stopped
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))
        self.assertFalse(watch._for_hotspot(st, write))  # another one runs
        state_store.save(st)
        with lock.command_lock("test"), mock.patch.object(watch, "RECORD_LOCK_SECONDS", 0.0):
            self.assertFalse(watch._for_hotspot(st, write))  # `twinfi stop` may be at work
        write.assert_not_called()
        self.assertTrue(watch._for_hotspot(st, write))
        write.assert_called_once_with()

    def test_no_countdown_for_a_hotspot_that_stopped(self) -> None:
        isolate_paths(self)
        mem, watcher = watch.Memory(), watch.Watcher(hotspot.StartOptions())
        with (
            mock.patch.object(watch, "idle_minutes", return_value=10),
            mock.patch.object(clients, "anyone_connected", return_value=False),
        ):
            watcher._idle(make_state(), mem)  # `twinfi stop` cleared the state meanwhile
        self.assertFalse(paths.IDLE_SINCE.exists())

    def test_a_restart_keeps_the_countdown(self) -> None:
        isolate_paths(self)
        mem, watcher, st = watch.Memory(), watch.Watcher(hotspot.StartOptions()), make_state()
        state_store.save(st)
        clock = [1000.0]  # seconds; the wall clock moves with the monotonic one, as in life
        base = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)

        class Wall(datetime):
            @classmethod
            def now(cls, tz: Optional[tzinfo] = None) -> "Wall":
                moment = base + timedelta(seconds=clock[0])
                return cls.fromtimestamp(moment.timestamp(), tz)

        with (
            mock.patch.object(watch, "idle_minutes", return_value=10),
            mock.patch.object(clients, "anyone_connected", return_value=False),
            mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(watch, "datetime", Wall),
        ):
            watcher._idle(st, mem)
            self.assertEqual(state_store.load_idle_since(), base + timedelta(seconds=1000))
            clock[0] += 300
            state_store.clear()  # the watcher's restart stopped the hotspot
            state_store.save(st)  # and started it again
            watcher._idle(st, mem)
        # Still idle since the first look, not since the restart.
        self.assertEqual(state_store.load_idle_since(), base + timedelta(seconds=1000))

    def run_idle(self, stop: mock.Mock, anyone: bool = False) -> mock.Mock:
        """Run a watcher whose hotspot stays up and whose idle time is over; the request_stop mock."""
        states = iter([make_state()] * 3 + [None])
        with (
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=make_state())),
            mock.patch.object(hotspot, "stop", stop),
            mock.patch.object(hotspot, "request_stop") as request_stop,
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(watch, "observe", side_effect=lambda st: watch.Observation(st is not None, True, None)),
            mock.patch.object(watch, "idle_minutes", return_value=5),
            mock.patch.object(watch, "IDLE_CHECK_SECONDS", 0.0),
            mock.patch.object(clients, "anyone_connected", return_value=anyone),
            mock.patch.object(watch, "idle_expired", side_effect=lambda _m, anyone, _n, _mem: not anyone),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        return request_stop

    def test_stops_the_hotspot_for_good(self) -> None:
        stop = mock.Mock()
        request_stop = self.run_idle(stop)
        request_stop.assert_called_once()  # like `twinfi stop`: nothing restarts it
        stop.assert_called_once()

    def test_a_connected_device_keeps_it_up(self) -> None:
        stop = mock.Mock()
        self.run_idle(stop, anyone=True)
        stop.assert_not_called()

    def test_not_knowing_who_is_connected_keeps_it_up(self) -> None:
        with (
            mock.patch.object(watch, "idle_minutes", return_value=1),
            mock.patch.object(clients, "anyone_connected", side_effect=RuntimeError("boom")),
        ):
            mem = watch.Memory(idle_since=time.monotonic() - 3600)
            self.assertIsNone(watch.Watcher(hotspot.StartOptions())._idle(make_state(), mem))

    def test_a_failed_stop_is_tried_again(self) -> None:
        stop = mock.Mock(side_effect=[TwinfiError("busy"), None])
        self.run_idle(stop)
        self.assertEqual(stop.call_count, 2)


class MeteredTests(unittest.TestCase):
    def setUp(self) -> None:
        mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        mock.patch.object(watch.Watcher, "_count_usage").start()
        self.addCleanup(mock.patch.stopall)

    def test_a_change_counts_when_seen_twice(self) -> None:
        mem = watch.Memory()
        self.assertFalse(watch.metered_changed(False, True, mem))
        self.assertTrue(watch.metered_changed(False, True, mem))
        self.assertIsNone(mem.metered_seen)

    def test_a_passing_change_is_ignored(self) -> None:
        mem = watch.Memory()
        self.assertFalse(watch.metered_changed(False, True, mem))
        self.assertFalse(watch.metered_changed(False, False, mem))  # back as it was
        self.assertFalse(watch.metered_changed(False, True, mem))
        self.assertFalse(watch.metered_changed(True, True, mem))

    def check(self, setting: str, computer: List[bool], announced: bool = False) -> List[Optional[str]]:
        """What ``_metered_change`` says on one check per value of ``computer``."""
        isolate_paths(self)
        config = model.normalize({})
        model.set_field(config, "metered", setting)
        store.save(config)
        self.announced = announced
        watcher, mem, st = watch.Watcher(hotspot.StartOptions()), watch.Memory(), make_state(metered=announced)
        reasons: List[Optional[str]] = []
        with mock.patch.object(nm, "computer_metered", side_effect=computer) as asked:
            for _ in computer:
                mem.metered_checked = float("-inf")
                reasons.append(watcher._metered_change(st, mem))
        if setting != "auto":
            asked.assert_not_called()
        return reasons

    @mock.patch.object(hotspot, "set_metered", return_value=False)
    @mock.patch.object(hotspot, "current")
    def test_auto_restarts_when_only_that_tells_them(self, current: mock.Mock, _told: mock.Mock) -> None:
        current.side_effect = lambda: make_state(metered=self.announced)
        reasons = self.check("auto", [True, True])
        self.assertIsNone(reasons[0])
        self.assertIn("connection is metered now", reasons[1] or "")
        self.assertIn("no longer metered", self.check("auto", [False, False], announced=True)[1] or "")
        self.assertEqual(self.check("auto", [False, False]), [None, None])

    def test_a_running_hotspot_tells_devices_without_a_restart(self) -> None:
        with (
            mock.patch.object(hotspot, "current", side_effect=make_state),
            mock.patch.object(hotspot, "set_metered", return_value=True) as told,
        ):
            self.assertEqual(self.check("auto", [True, True]), [None, None])
            self.assertTrue(told.call_args.args[1])
            told.reset_mock()
            seen = make_state()
            with mock.patch.object(hotspot, "current", return_value=make_state(metered=True)):
                self.assertTrue(watch.Watcher._announce_metered(seen))  # they know
            config = store.load()
            model.set_field(config, "metered", "no")
            store.save(config)
            self.assertTrue(watch.Watcher._announce_metered(seen))  # set while it waited for the lock
            told.assert_not_called()

    def test_a_failure_to_tell_them_restarts_nothing(self) -> None:
        for error in (TwinfiError("Another twinfi command is running."), OSError("disk full")):
            with mock.patch.object(hotspot, "current", side_effect=error):
                self.assertEqual(self.check("auto", [True, True]), [None, None])

    def test_a_fixed_setting_never_restarts(self) -> None:
        self.assertEqual(self.check("yes", [False, False], announced=True), [None, None])

    def test_looks_once_a_minute(self) -> None:
        isolate_paths(self)
        watcher, mem = watch.Watcher(hotspot.StartOptions()), watch.Memory()
        with mock.patch.object(nm, "computer_metered", return_value=True) as asked:
            watcher._metered_change(make_state(), mem)
            watcher._metered_change(make_state(), mem)
        asked.assert_called_once()

    def test_not_knowing_restarts_nothing(self) -> None:
        isolate_paths(self)
        watcher, mem = watch.Watcher(hotspot.StartOptions()), watch.Memory()
        with mock.patch.object(nm, "computer_metered", side_effect=RuntimeError("boom")):
            self.assertIsNone(watcher._metered_change(make_state(), mem))

    def test_the_watcher_restarts_the_hotspot(self) -> None:
        states = iter([make_state(), make_state(), None])
        with (
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=make_state())) as start,
            mock.patch.object(hotspot, "stop") as stop,
            mock.patch.object(state_store, "load", side_effect=lambda: next(states)),
            mock.patch.object(watch, "observe", side_effect=lambda st: watch.Observation(st is not None, True, None)),
            mock.patch.object(watch, "idle_minutes", return_value=None),
            mock.patch.object(watch.Watcher, "_metered_change", side_effect=["metered now", None]),
        ):
            self.assertEqual(watch.Watcher(hotspot.StartOptions(), poll=0.001).run(), 0)
        stop.assert_called_once()
        self.assertEqual(start.call_count, 2)
        self.assertTrue(start.call_args.args[0].automatic)  # a restart: it gives way to `twinfi stop`


class KeepOutTests(unittest.TestCase):
    """Where hostapd doesn't refuse a blocked device, the watcher sends it away at every look."""

    def test_every_look_sends_blocked_devices_away(self) -> None:
        isolate_paths(self)
        st = make_state(method="nmcli")
        states = iter([st, st, None])
        with (
            mock.patch("sys.stdout"),
            mock.patch("sys.stderr"),
            mock.patch.object(hotspot, "start", return_value=mock.Mock(state=st)),
            mock.patch.object(state_store, "load", side_effect=lambda: next(states, None)),
            mock.patch.object(watch, "observe", side_effect=lambda st: watch.Observation(st is not None, True, None)),
            mock.patch.object(watch, "idle_minutes", return_value=None),
            mock.patch.object(watch.Watcher, "_metered_change", return_value=None),
            mock.patch.object(watch.Watcher, "_count_usage"),
            mock.patch.object(watch.Watcher, "_end_passes"),
            mock.patch.object(watch.Watcher, "_follow_downtime"),
            mock.patch.object(clients, "keep_out", side_effect=[["aa:bb:cc:dd:ee:ff"], RuntimeError("boom")]) as out,
        ):
            watch.Watcher(hotspot.StartOptions(), poll=0.001).run()
        self.assertEqual(out.call_count, 2)  # it goes on after a failure


class GuestNetworkTests(unittest.TestCase):
    def test_puts_it_right_but_not_all_the_time(self) -> None:
        isolate_paths(self)
        st, mem = make_state(), watch.Memory()
        watcher = watch.Watcher(hotspot.StartOptions())
        with (
            mock.patch("sys.stderr"),
            mock.patch.object(hotspot, "guest_is_well", side_effect=[True, False, False]),
            mock.patch.object(hotspot, "mend_guest", side_effect=[None, RuntimeError("boom")]) as mend,
        ):
            for calls in (0, 1, 1):
                watcher._keep_guest_network(st, mem)
                self.assertEqual(mend.call_count, calls)
            mem.guest_mended -= watch.GUEST_MEND_SECONDS
            watcher._keep_guest_network(st, mem)  # it goes on after a failure
        self.assertEqual(mend.call_count, 2)


class SlowTests(unittest.TestCase):
    """Slowing the devices past the data_cap, on the hotspot they were counted on."""

    PHONE = "aa:bb:cc:dd:ee:ff"

    def setUp(self) -> None:
        isolate_paths(self)
        mock.patch("sys.stdout").start()
        self.addCleanup(mock.patch.stopall)

    def test_slows_nothing_on_another_hotspot(self) -> None:
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))  # stopped and started again
        with mock.patch.object(hotspot, "apply_data_cap") as apply:
            watch._slow(make_state(started_at="2026-01-02T10:00:00+00:00"), {self.PHONE})
        apply.assert_not_called()

    def test_slows_devices_on_its_own_hotspot(self) -> None:
        st = make_state()
        state_store.save(st)
        with mock.patch.object(hotspot, "apply_data_cap", return_value=([self.PHONE], [])) as apply:
            watch._slow(st, {self.PHONE})
        apply.assert_called_once_with({self.PHONE})


class GuestPassTests(unittest.TestCase):
    PHONE = "aa:bb:cc:dd:ee:ff"

    def setUp(self) -> None:
        isolate_paths(self)
        mock.patch("sys.stdout").start()
        self.addCleanup(mock.patch.stopall)
        self.apply = mock.patch.object(hotspot, "apply_blocklist", return_value=None).start()
        self.watcher, self.mem, self.st = watch.Watcher(hotspot.StartOptions()), watch.Memory(), make_state()
        state_store.save(self.st)

    def give(self, until: datetime) -> None:
        config = store.load()
        model.set_pass(config, self.PHONE, until, None)
        store.save(config)

    def look(self) -> None:
        self.mem.passes_checked = float("-inf")
        self.watcher._end_passes(self.st, self.mem)

    def test_a_pass_ends_in_a_block(self) -> None:
        self.give(datetime.now(timezone.utc) + timedelta(hours=1))
        self.look()
        self.apply.assert_not_called()
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.look()
        self.apply.assert_called_once_with([self.PHONE])
        config = store.load()
        self.assertEqual((config["blocked_macs"], config["guest_passes"]), ([self.PHONE], None))

    def test_a_block_that_failed_is_tried_again(self) -> None:
        self.st = make_state(method="hostapd")
        state_store.save(self.st)
        self.apply.return_value = "Couldn't block aa:bb:cc:dd:ee:ff"
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.look()
        self.look()  # the pass is gone, but the device isn't blocked yet
        self.assertEqual(self.apply.call_count, 2)
        self.st.blocked = [self.PHONE]  # it worked
        state_store.save(self.st)
        self.look()
        self.look()
        self.assertEqual(self.apply.call_count, 3)

    def test_a_block_that_raised_is_tried_again(self) -> None:
        self.st = make_state(method="hostapd")
        state_store.save(self.st)
        self.apply.side_effect = [TwinfiError("hostapd is gone"), None]
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.look()
        self.look()
        self.assertEqual(self.apply.call_count, 2)

    def test_an_unexpected_error_doesnt_end_the_watcher(self) -> None:
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        with mock.patch.object(store, "load", side_effect=RuntimeError("boom")), mock.patch("sys.stderr") as err:
            self.look()
        self.assertIn("ending guest passes", "".join(str(c.args[0]) for c in err.write.call_args_list))
        self.look()
        self.apply.assert_called_once_with([self.PHONE])

    def test_nothing_for_another_hotspot(self) -> None:
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))  # stopped and started again
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.look()
        self.apply.assert_not_called()
        self.assertIsNotNone(store.load()["guest_passes"])  # the next hotspot's watcher ends it

    def test_looks_every_so_often(self) -> None:
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.mem.passes_checked = time.monotonic()
        self.watcher._end_passes(self.st, self.mem)
        self.apply.assert_not_called()

    def test_a_busy_lock_is_tried_again(self) -> None:
        self.give(datetime.now(timezone.utc) - timedelta(seconds=1))
        with lock.command_lock("test"), mock.patch.object(watch, "RECORD_LOCK_SECONDS", 0.0):
            self.look()
        self.apply.assert_not_called()
        self.look()
        self.apply.assert_called_once_with([self.PHONE])


class DowntimeTests(unittest.TestCase):
    TV = "11:22:33:44:55:66"

    def setUp(self) -> None:
        isolate_paths(self)
        self.addCleanup(mock.patch.stopall)
        self.said = mock.patch.object(output, "info").start()
        self.warned = mock.patch.object(output, "warn").start()
        self.sync = mock.patch.object(hotspot, "sync_paused", return_value=([self.TV], [], {})).start()
        self.now = mock.patch.object(live, "local_now", return_value=datetime(2026, 1, 1, 20, 0)).start()
        self.watcher, self.mem, self.st = watch.Watcher(hotspot.StartOptions()), watch.Memory(), make_state()
        state_store.save(self.st)
        config = store.load()
        model.set_downtime(config, self.TV, "21:00-07:00")
        store.save(config)

    def look(self) -> None:
        self.mem.pauses_checked = float("-inf")
        self.watcher._follow_downtime(self.st, self.mem)

    def test_downtime_begins_and_ends(self) -> None:
        self.look()
        self.sync.assert_not_called()  # nothing to change: no lock taken
        self.now.return_value = datetime(2026, 1, 1, 21, 0)
        self.look()
        self.sync.assert_called_once_with()
        self.assertIn(self.TV, self.said.call_args.args[0])
        self.st.paused = {self.TV: 45056}
        self.look()
        self.sync.assert_called_once_with()
        self.now.return_value, self.sync.return_value = datetime(2026, 1, 2, 7, 0), ([], [self.TV], {})
        self.look()
        self.assertIn("internet again", self.said.call_args.args[0])

    def test_a_failure_is_said_once_and_tried_again(self) -> None:
        self.now.return_value, self.sync.return_value = datetime(2026, 1, 1, 21, 0), ([], [], {self.TV: "no flower"})
        self.look()
        self.look()
        self.assertEqual((self.sync.call_count, self.warned.call_count), (2, 1))

    def test_a_busy_lock_and_another_hotspot(self) -> None:
        self.now.return_value = datetime(2026, 1, 1, 21, 0)
        with lock.command_lock("test"), mock.patch.object(watch, "RECORD_LOCK_SECONDS", 0.0):
            self.look()
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))
        self.look()
        self.sync.assert_not_called()

    def test_looks_every_so_often(self) -> None:
        self.now.return_value = datetime(2026, 1, 1, 21, 0)
        self.mem.pauses_checked = time.monotonic()
        self.watcher._follow_downtime(self.st, self.mem)
        self.sync.assert_not_called()


class ScreenTimeTests(unittest.TestCase):
    """Time counts while a device really uses the internet, up to its screen time."""

    TV, PHONE = "11:22:33:44:55:66", "aa:bb:cc:dd:ee:ff"

    def setUp(self) -> None:
        isolate_paths(self)
        paths.RUN_DIR.mkdir(exist_ok=True)
        self.addCleanup(mock.patch.stopall)
        mock.patch("sys.stdout").start()
        self.watcher, self.mem, self.st = watch.Watcher(hotspot.StartOptions()), watch.Memory(), make_state()
        self.addCleanup(lambda: watch.release_history(self.mem))
        state_store.save(self.st)
        config = store.load()
        model.set_screen_time(config, self.TV, 1)
        store.save(config)
        self.day = date(2026, 1, 1)

    def look(self, tv: int, phone: int = 0, ago: float = 30.0) -> Dict[str, int]:
        """A count ``ago`` seconds after the last, with the bytes each device has used; today's record."""
        self.mem.usage_checked = time.monotonic() - ago
        radio = {
            mac: clients.StationStats(download_bytes=used, upload_bytes=0)
            for mac, used in ((self.TV, tv), (self.PHONE, phone))
        }
        with (
            mock.patch.object(clients, "stations", return_value=radio),
            mock.patch.object(watch, "today", side_effect=lambda: self.day),
        ):
            self.watcher._count_usage(self.st, self.mem)
        return state_store.load_screen_time(self.day)

    def test_only_use_counts_and_only_of_devices_with_a_screen_time(self) -> None:
        self.assertEqual(self.look(50_000_000), {})  # the first look: used when isn't known
        self.assertEqual(self.look(50_001_000), {})  # connected, but nobody uses it
        self.assertEqual(self.look(60_000_000, phone=9_000_000), {self.TV: 30})
        self.assertEqual(self.look(70_000_000), {self.TV: 60})

    def test_a_gap_isnt_time_used(self) -> None:
        self.look(1)
        self.assertEqual(self.look(90_000_000, ago=3600), {})  # the computer slept

    def test_a_paused_device_uses_none(self) -> None:
        self.look(1)
        self.st.paused = {self.TV: 45056}
        self.assertEqual(self.look(90_000_000), {})

    def test_a_new_day_starts_again(self) -> None:
        self.look(1)
        self.look(10_000_000)
        self.day = date(2026, 1, 2)
        self.assertEqual(state_store.load_screen_time(self.day), {})
        self.assertEqual(self.look(20_000_000), {self.TV: 30})

    def test_a_wrong_clock_doesnt_lose_the_day(self) -> None:
        self.look(1)
        self.look(10_000_000)
        for wrong in (date(1970, 1, 1), date(2025, 12, 30), date(2030, 1, 1), date(1970, 1, 1)):  # until NTP answers
            self.day = wrong
            self.look(20_000_000)
            self.look(30_000_000 + wrong.year * 1_000_000)
        self.day = date(2026, 1, 1)
        self.assertEqual(state_store.load_screen_time(self.day), {self.TV: 30})

    def test_a_full_disk_leaves_the_data_caps_working(self) -> None:
        self.look(1)
        with (
            mock.patch.object(state_store, "save_screen_time", side_effect=OSError("No space left")),
            mock.patch.object(output, "warn") as warned,
        ):
            self.look(10_000_000)
        self.assertIn("No space left", warned.call_args.args[0])
        self.assertEqual(state_store.load_usage()[self.TV]["last"], 10_000_000)

    def test_then_it_has_no_internet(self) -> None:
        self.look(1)
        self.look(10_000_000)
        self.look(20_000_000)
        with (
            mock.patch.object(live, "local_now", return_value=datetime(2026, 1, 1, 20, 0)),
            mock.patch.object(hotspot, "sync_paused", return_value=([self.TV], [], {})) as sync,
        ):
            self.watcher._follow_downtime(self.st, self.mem)
        sync.assert_called_once_with()


class DataCapTests(unittest.TestCase):
    PHONE = "aa:bb:cc:dd:ee:ff"

    def setUp(self) -> None:
        isolate_paths(self)
        mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(lambda: watch.release_history(self.mem))
        self.slow = mock.patch.object(watch, "_slow").start()
        self.watcher, self.mem = watch.Watcher(hotspot.StartOptions()), watch.Memory()
        self.period, self.day = "session", date(2026, 1, 1)
        self.caps: Dict[str, int] = {}

    def count(self, st: HotspotState, cap: Optional[int], *stations: Tuple[str, int], record: bool = True) -> None:
        """One count, with these devices connected (MAC, bytes this connection) and a cap in MB,
        on ``self.day`` with ``self.period`` as the data_cap_period."""
        radio = {mac: clients.StationStats(download_bytes=used, upload_bytes=0) for mac, used in stations}
        if record:
            state_store.save(st)  # the hotspot the watcher watches is the one recorded
        self.mem.usage_checked = float("-inf")
        with (
            mock.patch.object(clients, "stations", return_value=radio),
            mock.patch.object(watch, "data_cap", return_value=cap),
            mock.patch.object(watch, "data_cap_period", return_value=self.period),
            mock.patch.object(watch, "device_caps", return_value=self.caps),
            mock.patch.object(watch, "today", return_value=self.day),
        ):
            self.watcher._count_usage(st, self.mem)

    def set_total(self, cap: str, action: str) -> None:
        config = store.load()
        model.set_field(config, "total_cap", cap)
        model.set_field(config, "total_cap_action", action)
        store.save(config)

    def test_a_total_cap_slows_every_device(self) -> None:
        self.set_total("3MB", "slow")
        st, laptop = make_state(), "11:22:33:44:55:66"
        self.count(st, None, (self.PHONE, 2_000_000), (laptop, 900_000))
        self.slow.assert_not_called()
        self.count(st, None, (laptop, 1_100_000))  # the phone left, but what it used counts
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE, laptop})
        self.assertIsNone(self.mem.total_used_up)  # it goes on, slowly

    def test_a_total_cap_stops_the_hotspot(self) -> None:
        self.set_total("3MB", "stop")
        st = make_state()
        self.count(st, None, (self.PHONE, 2_000_000))
        self.assertIsNone(self.mem.total_used_up)
        self.count(st, None, (self.PHONE, 3_000_000))
        self.slow.assert_not_called()
        self.assertEqual(self.mem.total_used_up, 3)
        with mock.patch.object(hotspot, "stop") as stop, mock.patch.object(hotspot, "request_stop") as request:
            self.assertTrue(self.watcher._stop_used_up(3))
            stop.assert_called_once()
            request.assert_called_once()  # so nothing brings it back

    def test_a_total_cap_a_day_starts_again_at_midnight(self) -> None:
        self.set_total("3MB", "stop")
        self.period, st = "daily", make_state(started_at=self.YESTERDAY)
        self.count(st, None, (self.PHONE, 2_900_000))
        self.day = date(2026, 1, 2)
        self.count(st, None, (self.PHONE, 5_000_000))
        self.assertIsNone(self.mem.total_used_up)

    def test_says_once_when_most_of_the_total_cap_is_used(self) -> None:
        self.set_total("10MB", "slow")
        st = make_state()
        with mock.patch.object(output, "info") as info:
            for used in (7_000_000, 8_000_000, 8_500_000):
                self.count(st, None, (self.PHONE, used))
        said = [call.args[0] for call in info.call_args_list if "total_cap" in call.args[0]]
        self.assertEqual(len(said), 1)
        self.assertIn("80%", said[0])

    # Noon UTC: the same day in any time zone the tests run in.
    YESTERDAY = "2026-01-01T12:00:00+00:00"

    def test_a_daily_cap_counts_from_midnight(self) -> None:
        self.period, st = "daily", make_state(started_at=self.YESTERDAY)
        self.count(st, 1, (self.PHONE, 900_000))  # the day the hotspot started: counted from the start
        self.assertEqual(state_store.load_cap_day(), {"day": "2026-01-01", "base": {}})
        self.day = date(2026, 1, 2)
        self.count(st, 1, (self.PHONE, 1_500_000))  # what it had used at the last look was yesterday's
        self.slow.assert_not_called()
        self.assertEqual(state_store.load_cap_day(), {"day": "2026-01-02", "base": {self.PHONE: 900_000}})
        self.count(st, 1, (self.PHONE, 1_900_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_midnight_lets_a_capped_device_go(self) -> None:
        self.period, st = "daily", make_state(started_at=self.YESTERDAY, capped=[self.PHONE])
        state_store.save_usage({self.PHONE: {"counted": 0, "last": 2_000_000, "seconds": None}})  # yesterday's
        state_store.save_cap_day({"day": "2026-01-01", "base": {}})
        self.day = date(2026, 1, 2)
        self.count(st, 1, (self.PHONE, 2_000_000))
        self.slow.assert_called_once_with(mock.ANY, set())

    def test_a_clock_put_back_doesnt_start_a_new_day(self) -> None:
        self.period, st = "daily", make_state(started_at=self.YESTERDAY)
        self.day = date(2026, 1, 2)  # a clock running a day ahead
        self.count(st, 1, (self.PHONE, 900_000))
        self.day = date(2026, 1, 1)  # put right
        self.count(st, 1, (self.PHONE, 1_000_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})
        self.assertEqual(state_store.load_cap_day(), {"day": "2026-01-02", "base": {}})

    def test_a_new_watcher_keeps_the_days_start(self) -> None:
        self.period, self.day = "daily", date(2026, 1, 2)
        state_store.save_cap_day({"day": "2026-01-02", "base": {self.PHONE: 0}})
        self.count(make_state(started_at=self.YESTERDAY), 1, (self.PHONE, 1_500_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_turned_on_mid_day_counts_from_midnight(self) -> None:
        st = make_state(started_at=self.YESTERDAY)
        self.count(st, None, (self.PHONE, 900_000))
        self.day = date(2026, 1, 2)
        self.count(st, None, (self.PHONE, 1_200_000))
        self.period = "daily"
        self.count(st, 1, (self.PHONE, 1_950_000))  # 1.05 MB since midnight, not since the switch
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_a_restart_doesnt_charge_earlier_days(self) -> None:
        self.count(make_state(started_at=self.YESTERDAY), None, (self.PHONE, 1_500_000))
        self.day = date(2026, 1, 2)
        self.count(make_state(started_at=self.YESTERDAY), None, (self.PHONE, 1_500_000))
        state_store.clear()  # the watcher restarted the hotspot today; the count carries on
        self.period, st = "daily", make_state(started_at="2026-01-02T12:00:00+00:00")
        self.count(st, 1, (self.PHONE, 1_600_000))
        self.slow.assert_not_called()

    def test_without_a_record_a_new_watcher_counts_from_its_first_look(self) -> None:
        state_store.save_usage({self.PHONE: {"counted": 1_500_000, "last": 0, "seconds": None}})
        self.period, self.day = "daily", date(2026, 1, 3)
        self.count(make_state(started_at=self.YESTERDAY), 1, (self.PHONE, 100_000))
        self.slow.assert_not_called()

    def test_writes_the_days_start_again_after_a_restart(self) -> None:
        self.period, st = "daily", make_state(started_at=self.YESTERDAY)
        self.count(st, None, (self.PHONE, 1000))
        state_store.clear()  # the watcher's restart stopped the hotspot
        self.count(st, None, (self.PHONE, 1000))
        self.assertEqual(state_store.load_cap_day(), {"day": "2026-01-01", "base": {}})

    def test_a_session_cap_ignores_the_day(self) -> None:
        st = make_state(started_at=self.YESTERDAY)
        self.count(st, 1, (self.PHONE, 900_000))
        self.day = date(2026, 1, 2)
        self.count(st, 1, (self.PHONE, 1_500_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})
        # Midnight is noted all the same, for a switch to a daily cap.
        self.assertEqual(state_store.load_cap_day(), {"day": "2026-01-02", "base": {self.PHONE: 900_000}})

    def test_an_unreadable_days_start_is_none(self) -> None:
        paths.CAP_DAY.parent.mkdir(parents=True, exist_ok=True)
        for text in ("{not json", '{"day": 5, "base": {}}', "[]"):
            paths.CAP_DAY.write_text(text)
            self.assertIsNone(state_store.load_cap_day())
        state_store.save_cap_day({"day": "2026-01-01", "base": {}})
        state_store.clear()
        self.assertFalse(paths.CAP_DAY.exists())  # it belongs to the hotspot that stopped

    def history(self) -> usage.History:
        with mock.patch.object(watch, "today", return_value=self.day):  # the days kept are counted back from it
            self.watcher._save_history(self.mem)
        return state_store.load_history()["days"]

    def killed(self) -> Tuple[watch.Watcher, watch.Memory]:
        """The watcher killed (its lock goes with it), and a new one."""
        watch.release_history(self.mem)
        return watch.Watcher(hotspot.StartOptions()), watch.Memory()

    def pending_days(self) -> usage.History:
        return state_store.load_pending_history()["days"]

    def test_keeps_each_days_history(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))  # the start: all of it is today's
        self.count(st, None, (self.PHONE, 1500))
        self.day = date(2026, 1, 2)
        self.count(st, None, (self.PHONE, 400))  # reconnected: a new connection
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1500}, "2026-01-02": {self.PHONE: 400}})

    def test_a_watcher_killed_while_saving_doesnt_count_twice(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))
        noted = state_store.load_pending_history()
        self.history()
        state_store.save_pending_history(noted)  # as if killed between saving the history and the note
        self.watcher, self.mem = self.killed()
        self.count(st, None, (self.PHONE, 1200))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1200}})

    def test_counts_whatever_the_lock(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))
        with mock.patch.object(watch, "_for_hotspot"):  # a command held the lock: usage.json is behind
            self.count(st, None, (self.PHONE, 1500))
        self.watcher, self.mem = self.killed()
        self.count(st, None, (self.PHONE, 1600))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1600}})

    def test_a_short_hotspot_is_saved_when_the_watcher_ends(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1000}})

    def test_makes_the_directory_again(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        self.history()
        shutil.rmtree(paths.DATA_DIR)  # removed by hand, to start again
        self.count(make_state(), None, (self.PHONE, 1500))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 500}})

    def test_doesnt_bring_back_what_uninstall_removed(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        shutil.rmtree(paths.RUN_DIR)  # twinfi uninstall, while the watcher ended
        self.history()
        self.assertFalse(paths.DATA_DIR.exists())
        paths.DATA_DIR.mkdir(parents=True)  # --keep-config
        self.history()
        self.assertFalse(paths.RUN_DIR.exists())

    def test_doesnt_note_once_uninstall_removed_it(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        shutil.rmtree(paths.RUN_DIR)
        self.watcher._note_history(make_state(), self.mem, {})
        self.assertFalse(paths.RUN_DIR.exists())

    def test_one_watcher_keeps_the_history(self) -> None:
        st, first = make_state(), self.mem
        self.count(st, None, (self.PHONE, 1000))
        second = self.mem = watch.Memory()  # `twinfi run` while the service watches
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.count(st, None, (self.PHONE, 1000))
            self.count(st, None, (self.PHONE, 1500))
        self.assertIn("Another watcher keeps the usage history", out.getvalue())
        self.mem = first
        self.count(st, None, (self.PHONE, 1500))
        self.history()  # the first watcher ends
        watch.release_history(first)
        self.mem = second
        self.count(st, None, (self.PHONE, 1800))  # and the second takes over where it stopped
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1800}})

    def test_takes_over_after_another_hotspot(self) -> None:
        devices: usage.Usage = {self.PHONE: {"counted": 0, "last": 900, "seconds": None}}
        state_store.save_pending_history({"saves": 0, "hotspot": "A", "devices": devices, "days": {}})
        # This hotspot's count so far: no watcher kept its history (A's watcher held the history).
        state_store.save_usage({self.PHONE: {"counted": 500, "last": 10, "seconds": None}})
        st = make_state()
        self.count(st, None, (self.PHONE, 10))
        self.count(st, None, (self.PHONE, 50))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 550}})

    def test_takes_over_after_a_watcher_killed_while_saving(self) -> None:
        state_store.save_history({"saves": 6, "days": {}})
        state_store.save_pending_history({"saves": 5, "hotspot": "A", "devices": {}, "days": {}})
        state_store.save_usage({self.PHONE: {"counted": 3000, "last": 10, "seconds": None}})
        self.count(make_state(), None, (self.PHONE, 10))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 3010}})

    def test_lets_go_of_the_history_after_a_failure(self) -> None:
        st = make_state()
        with mock.patch.object(state_store, "load_pending_history", side_effect=ValueError("bad")):
            self.count(st, None, (self.PHONE, 1000))
        self.count(st, None, (self.PHONE, 1500))  # the failed count counted nothing: all of it now
        self.assertEqual(self.pending_days(), {"2026-01-01": {self.PHONE: 1500}})

    def test_makes_its_directory_readable(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        old = os.umask(0o077)
        try:
            self.history()
        finally:
            os.umask(old)
        self.assertEqual(paths.DATA_DIR.stat().st_mode & 0o777, 0o755)

    def test_drops_only_the_days_saved_already(self) -> None:
        st = make_state()
        state_store.save_history({"saves": 5, "days": {"2025-12-31": {self.PHONE: 7}}})
        devices: usage.Usage = {self.PHONE: {"counted": 0, "last": 1000, "seconds": None}}
        state_store.save_pending_history(
            {"saves": 4, "hotspot": st.started_at, "devices": devices, "days": {"2025-12-31": {self.PHONE: 7}}}
        )  # saved already: the last watcher was killed before it noted that
        with mock.patch.object(state_store, "load_history", side_effect=PermissionError("denied")):
            self.count(st, None, (self.PHONE, 1100))  # so it can't tell yet
            self.assertEqual(self.pending_days(), {"2025-12-31": {self.PHONE: 7}})  # nothing mixed in
        self.count(st, None, (self.PHONE, 1500))
        self.assertEqual(self.history(), {"2025-12-31": {self.PHONE: 7}, "2026-01-01": {self.PHONE: 500}})

    def test_counts_while_the_history_cant_be_read(self) -> None:
        st = make_state()
        state_store.save_history({"saves": 4, "days": {"2025-12-31": {self.PHONE: 5}}})
        with mock.patch.object(state_store, "load_history", side_effect=PermissionError("denied")):
            self.count(st, None, (self.PHONE, 1100))
        self.assertEqual(usage.by_device(state_store.load_usage()), {self.PHONE: 1100})  # the data_cap goes on
        self.count(st, None, (self.PHONE, 1500))
        self.assertEqual(self.history(), {"2025-12-31": {self.PHONE: 5}, "2026-01-01": {self.PHONE: 1500}})
        self.assertEqual(state_store.load_history()["saves"], 5)

    def test_counts_only_from_when_it_first_looks(self) -> None:
        state_store.save_usage({self.PHONE: {"counted": 0, "last": 1000, "seconds": None}})  # before the history
        self.count(make_state(), None, (self.PHONE, 1200))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 200}})

    def test_keeps_a_damaged_history_aside(self) -> None:
        paths.DATA_DIR.mkdir(parents=True)
        paths.HISTORY.write_text("{damaged")
        self.count(make_state(), None, (self.PHONE, 1000))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1000}})
        self.assertEqual([p.read_text() for p in paths.DATA_DIR.glob("history.json.corrupt-*")], ["{damaged"])

    def test_doesnt_save_over_a_history_it_cant_read(self) -> None:
        paths.DATA_DIR.mkdir(parents=True)
        state_store.save_history({"saves": 1, "days": {"2025-12-31": {self.PHONE: 5}}})
        self.count(make_state(), None, (self.PHONE, 1000))
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            self.watcher._save_history(self.mem)
        self.assertEqual(state_store.load_history()["days"], {"2025-12-31": {self.PHONE: 5}})
        self.assertEqual(self.pending_days(), {"2026-01-01": {self.PHONE: 1000}})  # for the next try

    def test_saves_every_so_often(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))
        self.assertFalse(paths.HISTORY.exists())  # not at every count: the disk lasts longer
        self.assertEqual(self.pending_days(), {"2026-01-01": {self.PHONE: 1000}})  # in /run
        self.mem.history_saved = float("-inf")
        self.count(st, None, (self.PHONE, 2000))
        self.assertEqual(state_store.load_history()["days"], {"2026-01-01": {self.PHONE: 2000}})
        self.assertEqual(self.pending_days(), {})

    def test_a_killed_watchers_counts_carry_over(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))
        self.count(st, None, (self.PHONE, 1500))  # then killed, before saving the history
        self.watcher, self.mem = self.killed()
        self.count(st, None, (self.PHONE, 1600))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1600}})

    def test_a_new_hotspot_keeps_what_wasnt_saved(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))  # then the watcher was killed
        state_store.clear()  # `twinfi stop`
        lifecycle.reap_stale()  # and a new start
        self.assertEqual(self.pending_days(), {"2026-01-01": {self.PHONE: 1000}})

    def test_another_hotspot_counts_from_its_start(self) -> None:
        watch.follow_hotspot(self.mem, "A", None)
        self.count(make_state(), None, (self.PHONE, 1000))
        watch.follow_hotspot(self.mem, "B", None)  # stopped and started by someone else
        self.count(make_state(started_at="2026-01-02T11:00:00+00:00"), None, (self.PHONE, 300))
        self.assertEqual(self.history(), {"2026-01-01": {self.PHONE: 1300}})

    def test_writes_nothing_once_its_hotspot_stopped(self) -> None:
        st = make_state(started_at="2026-01-02T10:00:00+00:00")
        self.count(st, None, (self.PHONE, 1000))
        state_store.clear()  # `twinfi stop` ran while the watcher was counting
        self.count(st, None, (self.PHONE, 2000), record=False)
        self.assertFalse(paths.USAGE.exists())

    def test_writes_nothing_for_another_hotspot(self) -> None:
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))  # stopped and started again
        self.count(make_state(started_at="2026-01-02T10:00:00+00:00"), None, (self.PHONE, 1000), record=False)
        self.assertFalse(paths.USAGE.exists())

    def test_counts_for_status_without_a_cap(self) -> None:
        self.count(make_state(), None, (self.PHONE, 1000))
        self.assertEqual(usage.by_device(state_store.load_usage()), {self.PHONE: 1000})
        self.slow.assert_not_called()

    def test_slows_a_device_past_the_cap_once(self) -> None:
        st = make_state()
        self.count(st, 1, (self.PHONE, 999_999))
        self.slow.assert_not_called()
        self.count(st, 1, (self.PHONE, 1_000_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})
        st.capped = [self.PHONE]
        self.count(st, 1, (self.PHONE, 2_000_000))
        self.slow.assert_called_once()  # already slowed

    def test_a_devices_own_cap(self) -> None:
        self.caps = {self.PHONE: 2}
        st = make_state()
        self.count(st, 1, (self.PHONE, 1_500_000))
        self.slow.assert_not_called()
        self.count(st, None, (self.PHONE, 2_000_000))  # its own, even with no data_cap
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_the_device_caps_come_from_the_running_profile(self) -> None:
        config = model.normalize({})
        model.set_cap(config, self.PHONE, 500, None)
        store.save(config)
        self.assertEqual(watch.device_caps(make_state()), {self.PHONE: 500})

    def test_a_raised_cap_lets_it_go(self) -> None:
        st = make_state(capped=[self.PHONE])
        self.count(st, 5, (self.PHONE, 2_000_000))
        self.slow.assert_called_once_with(mock.ANY, set())

    def test_reconnecting_doesnt_reset_the_count(self) -> None:
        st = make_state()
        self.count(st, 1, (self.PHONE, 600_000))
        self.count(st, 1, (self.PHONE, 500_000))  # a new connection counts from 0
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_writes_nothing_until_a_device_is_counted(self) -> None:
        self.count(make_state(), None)
        self.assertFalse(paths.USAGE.exists())

    def test_a_restart_doesnt_lose_the_count(self) -> None:
        st = make_state()
        self.count(st, None, (self.PHONE, 1000))
        state_store.clear()  # the watcher's restart stopped the hotspot
        self.count(st, None)
        self.assertEqual(usage.by_device(state_store.load_usage()), {self.PHONE: 1000})

    def test_carries_on_from_an_earlier_watchers_count(self) -> None:
        state_store.save_usage({self.PHONE: {"counted": 900_000, "last": 0, "seconds": None}})
        self.count(make_state(), 1, (self.PHONE, 100_000))
        self.slow.assert_called_once_with(mock.ANY, {self.PHONE})

    def test_a_busy_lock_is_tried_again(self) -> None:
        self.slow.side_effect = TwinfiError("busy")
        self.count(make_state(), 1, (self.PHONE, 1_000_000))
        self.slow.side_effect = None
        self.count(make_state(), 1, (self.PHONE, 1_000_000))
        self.assertEqual(self.slow.call_count, 2)

    def test_the_cap_comes_from_the_running_profile(self) -> None:
        config = model.normalize({})
        model.set_field(config, "data_cap", "2GB")
        store.save(config)
        self.assertEqual(watch.data_cap(make_state()), 2000)
