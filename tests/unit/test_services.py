import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, NoReturn, Optional

from tests.support import FakeShell, as_root, isolate_paths
from tests.support import make_state as support_state
from twinfi_cli import state as state_store
from twinfi_cli.config import model, store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import AlreadyRunning, HardwareError, PermissionDenied, SetupError, TwinfiError, UsageError
from twinfi_cli.hw import interfaces
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.hw.interfaces import StaLink, WifiInterface
from twinfi_cli.net import clients, supervisor
from twinfi_cli.net.channels import Channel
from twinfi_cli.net.strategies import StartContext, Strategy
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.services import guard, hotspot, watch
from twinfi_cli.state import HotspotState


def make_state(**changes: object) -> HotspotState:
    return support_state(**{"method": "fake", "sta_ssid_at_start": "Home", **changes})


class FakeStrategy(Strategy):
    keeps_wifi = True

    def __init__(self, name: str, reason: Optional[str] = None, error: Optional[str] = None):
        self.name = name
        self.description = f"fake {name}"
        self.reason = reason
        self.error = error
        self.rolled_back = False
        self.started = False

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        return self.reason

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        tx.on_rollback("undo", lambda: setattr(self, "rolled_back", True))
        if self.error:
            raise SetupError(self.error)
        self.started = True
        return make_state(method=self.name, channel=ctx.channel.number)

    def stop(self, state: HotspotState) -> None:
        pass


def stops_after(watcher: watch.Watcher, obs: watch.Observation) -> Callable[[HotspotState], watch.Observation]:
    """An ``observe`` that returns ``obs`` and asks ``watcher`` to stop."""

    def observe(_st: HotspotState) -> watch.Observation:
        watcher.stop_event.set()
        return obs

    return observe


def running() -> HotspotState:
    """The saved state of a hotspot the test expects to be up."""
    st = state_store.load()
    assert st is not None, "no hotspot is running"
    return st


CAP = HardwareCapability("wlo1", "phy0", True, True, True, True, 1)
IFACE = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", "Home")


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        as_root(self)
        self.out = mock.patch("sys.stdout").start()
        self.err = mock.patch("sys.stderr").start()
        self.addCleanup(mock.patch.stopall)
        mock.patch("twinfi_cli.services.hotspot.interfaces.client_interfaces", return_value=[IFACE]).start()
        mock.patch("twinfi_cli.services.hotspot.capability.probe", return_value=CAP).start()
        mock.patch("twinfi_cli.services.hotspot.interfaces.sta_link", return_value=StaLink("Home", 2437)).start()
        mock.patch("twinfi_cli.services.hotspot.interfaces.reg_country", return_value="IN").start()
        mock.patch("twinfi_cli.services.hotspot.nm.scan", return_value="").start()


class StartTests(ServiceTestCase):
    def test_first_available_strategy_wins(self) -> None:
        a, b = FakeStrategy("a", reason="missing"), FakeStrategy("b")
        result = hotspot.start(hotspot.StartOptions(), [a, b])
        self.assertEqual(result.strategy, b)
        self.assertEqual(result.skipped, {"a": "missing"})
        self.assertEqual(result.state.channel, 6)  # follows the STA on 2437 MHz
        self.assertEqual(running().method, "b")

    def test_failed_strategy_is_rolled_back_and_next_tried(self) -> None:
        a, b = FakeStrategy("a", error="hostapd exploded"), FakeStrategy("b")
        result = hotspot.start(hotspot.StartOptions(), [a, b])
        self.assertTrue(a.rolled_back)
        self.assertEqual(result.strategy.name, "b")

    def test_all_fail_reports_every_reason(self) -> None:
        with self.assertRaises(TwinfiError) as ctx:
            hotspot.start(hotspot.StartOptions(), [FakeStrategy("a", reason="nope"), FakeStrategy("b", error="boom")])
        self.assertEqual(ctx.exception.hints, ["a: nope", "b: boom"])
        self.assertIsNone(state_store.load())

    def test_start_applies_the_profiles_speed_limits(self) -> None:
        hotspot.remember_limit("11:22:33:44:55:66", 500)
        with mock.patch.object(clients, "set_limit") as set_limit:
            result = hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        set_limit.assert_called_once_with(result.state, "11:22:33:44:55:66", 500)

    def test_profile_blocklist_reaches_the_strategy(self) -> None:
        config = store.load()
        model.set_blocked(config, "AA:BB:CC:DD:EE:FF", True)
        store.save(config)
        seen: List[Optional[List[str]]] = []

        class Recording(FakeStrategy):
            def unavailable(self, ctx: StartContext) -> Optional[str]:
                seen.append(ctx.blocked)
                return None

        strategy = Recording("a")
        hotspot.start(hotspot.StartOptions(), [strategy])
        self.assertEqual(seen, [["aa:bb:cc:dd:ee:ff"]])

    def test_apply_blocklist(self) -> None:
        with mock.patch.object(hotspot, "current", return_value=None):
            self.assertIsNone(hotspot.apply_blocklist(["aa:bb:cc:dd:ee:ff"]))
        with mock.patch.object(hotspot, "current", return_value=make_state(method="nmcli")):
            self.assertIn("can't block devices", hotspot.apply_blocklist(["aa:bb:cc:dd:ee:ff"]) or "")
        st = make_state(method="hostapd", blocked=["11:22:33:44:55:66"])
        with (
            mock.patch.object(hotspot, "current", return_value=st),
            mock.patch.object(clients, "disconnect", side_effect=SetupError("no")),
            mock.patch.object(clients, "unblock") as unblock,
        ):
            message = hotspot.apply_blocklist(["aa:bb:cc:dd:ee:ff"])
        self.assertIn("hostapd refused to block aa:bb:cc:dd:ee:ff", message or "")
        unblock.assert_called_once_with(st, "11:22:33:44:55:66")

    def test_start_options_are_kept_for_resume(self) -> None:
        opts = hotspot.StartOptions(method="a", allow_disconnect=True)
        hotspot.start(opts, [FakeStrategy("a")])
        saved = running().start_options
        self.assertEqual(saved, {"method": "a", "interface": None, "allow_disconnect": True, "profile": "default"})

        again = hotspot.with_resume_options(hotspot.StartOptions(), saved)
        self.assertEqual(
            (again.method, again.interface, again.allow_disconnect, again.profile), ("a", None, True, "default")
        )
        # What is given now wins; junk in the marker is ignored.
        mine = hotspot.with_resume_options(hotspot.StartOptions(method="b"), {"method": "a", "interface": 3})
        self.assertEqual((mine.method, mine.interface, mine.allow_disconnect), ("b", None, False))

    def test_a_stop_request_holds_off_automatic_restarts_only(self) -> None:
        hotspot.request_stop()
        with self.assertRaises(hotspot.StopRequested):
            hotspot.start(hotspot.StartOptions(automatic=True), [FakeStrategy("a")])
        self.assertIsNone(state_store.load())
        # A start someone asks for goes ahead, and lets restarts happen again.
        hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        self.assertFalse(paths.STOP_REQUEST.exists())

    def test_start_with_another_profile_leaves_the_active_one(self) -> None:
        config = store.load()
        model.create_profile(config, "travel", None)
        config["profiles"]["travel"]["password"] = "travelpass1"
        config["profiles"]["travel"]["ssid"] = "Travel"
        store.save(config)
        seen = []

        class Recording(FakeStrategy):
            def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
                seen.append((ctx.ssid, ctx.password))
                return super().start(ctx, tx)

        hotspot.start(hotspot.StartOptions(profile="travel"), [Recording("a")])
        self.assertEqual(seen, [("Travel", "travelpass1")])
        self.assertEqual(running().profile, "travel")
        self.assertEqual(model.active_name(store.load()), "default")  # nothing switched
        # A profile that's gone (or has no password yet) means the active one.
        self.assertEqual(hotspot.load_settings(hotspot.StartOptions(profile="gone"))["active_profile"], "default")

    def test_clearing_the_blocklist_of_a_hotspot_that_cant_block(self) -> None:
        with mock.patch.object(hotspot, "current", return_value=make_state(method="nmcli")):
            self.assertIsNone(hotspot.apply_blocklist(None))

    def test_apply_limits(self) -> None:
        with mock.patch.object(hotspot, "current", return_value=None):
            self.assertIsNone(hotspot.apply_limits({"aa:bb:cc:dd:ee:ff": 500}))
        st = make_state(client_limits={"11:22:33:44:55:66": {"pref": 1, "kbps": 100}})
        with (
            mock.patch.object(hotspot, "current", return_value=st),
            mock.patch.object(clients, "set_limit", side_effect=SetupError("no tc")),
            mock.patch.object(clients, "clear_limit") as clear,
        ):
            message = hotspot.apply_limits({"aa:bb:cc:dd:ee:ff": 500})
        self.assertIn("Couldn't limit aa:bb:cc:dd:ee:ff now", message or "")
        clear.assert_called_once_with(st, "11:22:33:44:55:66")
        with mock.patch.object(hotspot, "current", return_value=make_state()):
            self.assertIsNone(hotspot.apply_limits(None))  # nothing to change

    def test_remember_limit_saves_the_profile(self) -> None:
        self.assertTrue(hotspot.remember_limit("aa:bb:cc:dd:ee:ff", 500))
        self.assertEqual(store.load()["client_limits"], {"aa:bb:cc:dd:ee:ff": 500})
        self.assertTrue(hotspot.remember_limit("aa:bb:cc:dd:ee:ff", None))
        self.assertFalse(hotspot.remember_limit("aa:bb:cc:dd:ee:ff", None))

    def test_remember_block_saves_the_profile(self) -> None:
        hotspot.remember_block("aa:bb:cc:dd:ee:ff", True)
        hotspot.remember_block("aa:bb:cc:dd:ee:ff", True)  # once only
        self.assertEqual(store.load()["blocked_macs"], ["aa:bb:cc:dd:ee:ff"])
        hotspot.remember_block("aa:bb:cc:dd:ee:ff", False)
        self.assertIsNone(store.load()["blocked_macs"])

    def test_lost_speed_limit_does_not_fail_the_start(self) -> None:
        hotspot.remember_limit("11:22:33:44:55:66", 500)
        with mock.patch.object(clients, "set_limit", side_effect=SetupError("no tc")):
            result = hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        self.assertIn("The speed limit for 11:22:33:44:55:66 was lost: no tc", result.state.notes)
        self.assertEqual(running().notes, result.state.notes)

    def test_generates_password_once(self) -> None:
        result = hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        self.assertTrue(result.generated_password)
        self.assertEqual(store.load()["password"], result.generated_password)

    def test_refuses_when_already_running(self) -> None:
        state_store.save(make_state())
        with mock.patch.object(hotspot, "is_alive", return_value=True):
            with self.assertRaises(AlreadyRunning):
                hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])

    def test_cleans_up_stale_state(self) -> None:
        state_store.save(make_state(method="hostapd"))
        stale = mock.Mock()
        with (
            mock.patch.object(hotspot, "is_alive", return_value=False),
            mock.patch("twinfi_cli.net.strategies.for_state", return_value=stale),
        ):
            hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        stale.stop.assert_called_once()

    def test_requires_root(self) -> None:
        with mock.patch("os.geteuid", return_value=1000):
            with self.assertRaises(PermissionDenied):
                hotspot.start(hotspot.StartOptions(), [])

    def test_no_ap_mode(self) -> None:
        no_ap = HardwareCapability("wlo1", "phy0", False, True, False, True, 1)
        with mock.patch("twinfi_cli.services.hotspot.capability.probe", return_value=no_ap):
            with self.assertRaises(HardwareError):
                hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])

    def test_wait_sta_used_when_requested(self) -> None:
        with mock.patch("twinfi_cli.services.hotspot.interfaces.wait_for_sta", return_value=None) as wait:
            result = hotspot.start(hotspot.StartOptions(wait_sta=5), [FakeStrategy("a")])
        wait.assert_called_once_with("wlo1", 5)
        self.assertEqual(result.state.channel, 6)

    def test_waits_for_wifi_without_holding_the_lock(self) -> None:
        # After resume the wait can take 30 s; other twinfi actions must not fail meanwhile.
        from twinfi_cli.core import lock

        def wait(*_: object) -> None:
            with lock.command_lock("config", wait_seconds=0):
                pass  # raises if start already holds the lock
            return None

        with mock.patch("twinfi_cli.services.hotspot.interfaces.wait_for_sta", side_effect=wait):
            hotspot.start(hotspot.StartOptions(wait_sta=5), [FakeStrategy("a")])


class InterfaceSelectionTests(ServiceTestCase):
    def test_prefers_connected(self) -> None:
        idle = WifiInterface("wlan9", "bb", "phy1", "managed", "UP", None)
        with mock.patch("twinfi_cli.services.hotspot.interfaces.client_interfaces", return_value=[idle, IFACE]):
            self.assertEqual(hotspot.select_interface(None, None).name, "wlo1")

    def test_configured_missing(self) -> None:
        with self.assertRaises(UsageError):
            hotspot.select_interface("wlx1", None)

    def test_override_and_none(self) -> None:
        self.assertEqual(hotspot.select_interface("zzz", "wlo1").name, "wlo1")
        with mock.patch("twinfi_cli.services.hotspot.interfaces.client_interfaces", return_value=[]):
            with self.assertRaises(HardwareError):
                hotspot.select_interface(None, None)


class StopStatusTests(ServiceTestCase):
    def test_stop(self) -> None:
        self.assertIsNone(hotspot.stop())
        state_store.save(make_state())
        strategy = mock.Mock()
        with mock.patch("twinfi_cli.net.strategies.for_state", return_value=strategy):
            stopped = hotspot.stop()
            self.assertEqual(stopped.ssid if stopped else None, "S")
        strategy.stop.assert_called_once()
        self.assertIsNone(state_store.load())

    def test_is_alive(self) -> None:
        st = make_state(method="hostapd")
        self.assertFalse(hotspot.is_alive(st))
        (paths.SYSFS_NET / "wlo1_ap").mkdir()
        with (
            mock.patch("twinfi_cli.services.hotspot.iface.is_broadcasting", return_value=True),
            mock.patch("twinfi_cli.net.strategies.HostapdStrategy.daemons_running", return_value=True),
        ):
            self.assertTrue(hotspot.is_alive(st))
            self.assertTrue(hotspot.is_alive(make_state(method="nmcli")))
        with mock.patch("twinfi_cli.services.hotspot.iface.is_broadcasting", return_value=False):
            self.assertFalse(hotspot.is_alive(st))

    def test_status_payload(self) -> None:
        state_store.save(make_state())
        with (
            mock.patch.object(hotspot, "is_alive", return_value=True),
            mock.patch("twinfi_cli.services.hotspot.clients.list_clients", return_value=[]),
            mock.patch("twinfi_cli.services.hotspot.interfaces.list_wifi_interfaces", return_value=[IFACE]),
        ):
            data = hotspot.status()
            self.assertTrue(data["active"])
            hotspot_json = data["hotspot"]
            self.assertEqual(hotspot_json["ssid"] if hotspot_json else None, "S")
            self.assertEqual(data["interfaces"][0]["connected_ssid"], "Home")
            self.assertEqual(hotspot.with_running_state("x").ssid, "S")
        with (
            mock.patch.object(hotspot, "is_alive", return_value=False),
            mock.patch("twinfi_cli.services.hotspot.interfaces.list_wifi_interfaces", return_value=[]),
        ):
            data = hotspot.status()
            self.assertTrue(data["stale"])
            with self.assertRaises(TwinfiError):
                hotspot.with_running_state("x")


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
            mock.patch.object(hotspot, "is_alive", return_value=True),
        ):
            obs = watch.observe(make_state())
        self.assertEqual(obs.sta_channel, Channel(11, "bg"))
        self.assertIsInstance(threading.Event(), type(watch.Watcher(hotspot.StartOptions()).stop_event))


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


if __name__ == "__main__":
    unittest.main()
