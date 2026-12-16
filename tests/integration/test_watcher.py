"""The real watcher loop against the simulated system, on a fake clock: idle_stop end to end.

The watcher polls, reads the profile, asks the radio who is connected, records
when the hotspot went idle for ``twinfi status``, and finally stops the
hotspot the way ``twinfi stop`` does. Here it does all of that for real; only
time is simulated, so minutes pass in moments.
"""

import io
import threading
import unittest.mock as mock
from contextlib import redirect_stderr, redirect_stdout
from typing import Callable, Dict, List, Optional

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli.core import paths
from twinfi_cli.services import hotspot, watch

GIVE_UP = 3600.0  # simulated seconds: a watcher still going by then has failed the test


class FakeClock(threading.Event):
    """The watcher's clock and its stop event in one: each wait moves time on by the
    poll interval and then runs whatever ``events`` (seconds -> action) fell due."""

    def __init__(self, events: Optional[Dict[float, Callable[[], None]]] = None):
        super().__init__()
        self.now = 0.0
        self.events = sorted((events or {}).items())

    def monotonic(self) -> float:
        return self.now

    def wait(self, timeout: Optional[float] = None) -> bool:
        self.now += timeout or 0.0
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()
        if self.now > GIVE_UP:
            self.set()
        return self.is_set()


class IdleStopWatcherTests(FakeWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.twinfi("config", "--set", "idle_stop=1")[0], 0)
        self.log = io.StringIO()

    def watch(self, clock: FakeClock) -> int:
        """Start the hotspot and watch it, as `twinfi run` does, on ``clock``; the exit code."""
        watcher = watch.Watcher(hotspot.StartOptions())
        watcher.stop_event = clock
        with mock.patch.object(watch, "time", clock), redirect_stdout(self.log), redirect_stderr(self.log):
            return watcher.run()

    def assert_stopped_for_good(self, clock: FakeClock) -> None:
        self.assertLess(clock.now, GIVE_UP, "the watcher never stopped the hotspot")
        self.assertIsNone(self.state())
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        self.assertTrue(paths.STOP_REQUEST.exists())  # like `twinfi stop`: nothing restarts it
        self.assertFalse(paths.IDLE_SINCE.exists())
        self.assertIn("No device has been connected for 1 min (idle_stop)", self.log.getvalue())

    def test_an_unused_hotspot_stops_itself(self) -> None:
        clock = FakeClock()
        self.assertEqual(self.watch(clock), 0)
        self.assert_stopped_for_good(clock)
        # The first look finds no device (at the first poll); a minute later it stops.
        self.assertEqual(clock.now, watch.POLL_SECONDS + 60)

    def test_a_device_keeps_it_up_until_it_leaves(self) -> None:
        stops_at: List[Optional[str]] = []

        def leave() -> None:
            self.update_world(stations=[])

        def look() -> None:
            stops_at.append(self.status_json()["idle_stop_at"])

        self.update_world(stations=[{"mac": PHONE}])
        clock = FakeClock({120.0: look, 300.0: leave, 340.0: look})
        self.assertEqual(self.watch(clock), 0)
        self.assert_stopped_for_good(clock)
        self.assertEqual(clock.now, 305 + 60)  # the first look after it left, then a minute
        connected, idle = stops_at
        self.assertIsNone(connected)
        self.assertIsNotNone(idle)  # what `twinfi status` and the app show
