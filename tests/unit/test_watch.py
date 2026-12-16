"""The watcher: when it restarts the hotspot, and how."""

import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn, Optional

from tests.unit.service_helpers import IFACE, make_state, stops_after
from twinfi_cli import state as state_store
from twinfi_cli.config import model
from twinfi_cli.core import paths
from twinfi_cli.core.errors import AlreadyRunning, TwinfiError
from twinfi_cli.hw import interfaces
from twinfi_cli.hw.interfaces import StaLink
from twinfi_cli.net.channels import Channel
from twinfi_cli.services import hotspot, watch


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
                watcher._wait_for_wifi()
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

    def test_signal_handlers(self) -> None:
        watcher = watch.Watcher(hotspot.StartOptions())
        with mock.patch("signal.signal") as sig:
            watcher.install_signal_handlers()
        handler = sig.call_args_list[0][0][1]
        handler(15, None)
        self.assertTrue(watcher.stop_event.is_set())

    def test_observe(self) -> None:
        self.assertFalse(watch.observe(None).state_present)
        with (
            mock.patch.object(interfaces, "sta_link", return_value=StaLink("x", 2462)),
            mock.patch.object(hotspot, "is_alive", side_effect=[True, False]),
        ):
            obs = watch.observe(make_state())
            self.assertFalse(watch.observe(make_state()).alive)
        self.assertTrue(obs.alive)
        self.assertEqual(obs.sta_channel, Channel(11, "bg"))
        self.assertIsInstance(threading.Event(), type(watch.Watcher(hotspot.StartOptions()).stop_event))
