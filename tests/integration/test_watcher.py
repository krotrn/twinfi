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
from typing import Callable, Dict, List, Optional, cast

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli.core import paths
from twinfi_cli.hw import interfaces
from twinfi_cli.services import hotspot, rejoin, watch
from twinfi_cli.state import HotspotState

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


class LostWifiTests(FakeWorldTestCase):
    """A card on one channel at a time loses its Wi-Fi: the hotspot stays, and moves once that is back."""

    def setUp(self) -> None:
        super().setUp()
        self.starts: List[float] = []
        self.clock = FakeClock()
        self.update_world(known={"u-home": "Home"})

    def lose(self) -> None:
        self.wifi_at(None)

    def wifi_at(self, freq: Optional[int]) -> None:
        world = dict(self.world["ifaces"])
        world["wlo1"] = {**world["wlo1"], "link": {"ssid": "Home", "freq": freq} if freq else None}
        self.update_world(ifaces=world)

    def watch(self, until: float, events: Dict[float, Callable[[], None]], wait_sta: float = 0.0) -> str:
        """What the watcher says while it watches a hotspot for ``until`` seconds."""
        log = io.StringIO()
        self.clock = FakeClock({**events, until: lambda: self.clock.set()})
        watcher = watch.Watcher(hotspot.StartOptions(wait_sta=wait_sta))
        watcher.stop_event = self.clock
        start = hotspot.start

        def counted(opts: hotspot.StartOptions) -> hotspot.StartResult:
            self.starts.append(self.clock.now)
            return start(opts)

        with mock.patch.object(watch, "time", self.clock), mock.patch.object(hotspot, "start", counted):
            with redirect_stdout(log), redirect_stderr(log):
                self.assertEqual(watcher.run(), 0)
        return log.getvalue()

    def test_it_moves_to_the_wifis_new_channel(self) -> None:
        def back() -> None:
            self.update_world(in_range=[{"ssid": "Home", "freq": 2412}])

        def joined() -> None:
            if any(call[:6] == ["nmcli", "--wait", "0", "connection", "up", "uuid"] for call in self.world["calls"]):
                self.wifi_at(2412)

        found: List[Optional[HotspotState]] = []
        events = {
            10.0: self.lose,
            400.0: back,
            800.0: lambda: found.append(self.state()),
            **{float(at): joined for at in range(401, 700)},
        }
        said = self.watch(900, events)
        self.assertIn("your WiFi 'Home' is back, on channel 1", said)
        self.assertEqual(len(self.starts), 2, said)  # up all the time until then
        self.assertGreater(self.starts[1], 400)
        self.assertLess(self.starts[1], 400 + 160 + 10)
        self.assertEqual([(st.channel, st.sta_ssid_at_start) for st in found if st], [(1, "Home")])

    def test_it_stays_up_while_the_wifi_is_away(self) -> None:
        said = self.watch(1500, {10.0: self.lose})
        self.assertEqual(self.starts, [0.0], said)

    def test_a_card_that_cannot_look(self) -> None:
        """It makes room blindly, but not for ever on one channel: the Wi-Fi gets another chance."""
        self.update_world(scan_fails=True)
        said = self.watch(1500, {10.0: self.lose})
        self.assertIn("the WiFi connection was lost", said)
        self.assertGreaterEqual(len(self.starts), 3)
        self.assertLessEqual(len(self.starts), 4)

    def test_a_look_that_goes_wrong_does_not_end_the_watcher(self) -> None:
        with mock.patch.object(interfaces, "scan", side_effect=ValueError("odd output")):
            said = self.watch(300, {10.0: self.lose})
        self.assertIn("Unexpected error while looking for the WiFi: odd output", said)
        self.assertEqual((self.starts, self.clock.now), ([0.0], 300))

    def test_the_move_is_not_blamed_on_the_speed_settings(self) -> None:
        def found(this: rejoin.Rejoin, _st: HotspotState, _linked: bool, now: float) -> Optional[str]:
            this.leaving = now == 50.0
            return "your WiFi is back" if this.leaving else None

        with mock.patch.object(rejoin.Rejoin, "look", found), mock.patch.object(watch, "blames_speed", lambda *_: True):
            said = self.watch(100, {})
        self.assertEqual(len(self.starts), 2, said)
        self.assertNotIn("most compatible speed", said)

    def test_a_new_hotspot_has_nothing_to_do_with_the_last_ones_wifi(self) -> None:
        def someone_starts_another() -> None:
            self.lose()
            self.assertEqual(self.twinfi("stop")[0], 0)
            self.assertEqual(self.twinfi("start")[0], 0)
            self.update_world(in_range=[{"ssid": "Home", "freq": 2412}])

        said = self.watch(900, {12.0: someone_starts_another})
        self.assertNotIn("is back", said)

    def test_a_restart_meanwhile_remembers_the_wifi(self) -> None:
        def restart_without_wifi() -> None:
            self.assertEqual(self.twinfi("restart")[0], 0)
            self.assertIsNone(cast(HotspotState, self.state()).sta_ssid_at_start)
            self.update_world(in_range=[{"ssid": "Home", "freq": 2412}])

        said = self.watch(300, {10.0: self.lose, 100.0: restart_without_wifi})
        self.assertIn("your WiFi 'Home' is back, on channel 1", said)

    def test_a_boot_service_that_waited_in_vain_still_looks(self) -> None:
        self.lose()
        self.update_world(in_range=[{"ssid": "Home", "freq": 2412}])
        self.assertIn("is back", self.watch(200, {}, wait_sta=1.0))

    def test_told_to_stop_while_it_looks_it_leaves_the_hotspot_up(self) -> None:
        def look(_iface: str, *_names: str) -> List[interfaces.StaLink]:
            self.clock.set()  # `twinfi disable`
            return [interfaces.StaLink("Home", 2412, -40)]

        with mock.patch.object(interfaces, "scan", look):
            said = self.watch(900, {10.0: self.lose})
        self.assertNotIn("is back", said)

    def test_a_hotspot_whose_settings_are_lost_gives_the_wifi_way(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "vpn=on")[0], 0)
        with mock.patch.object(hotspot, "settings_lost", return_value=True):
            said = self.watch(200, {10.0: self.lose})
        self.assertIn("its settings are lost: the WiFi connection was lost", said)
