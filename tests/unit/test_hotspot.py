"""Starting and stopping the hotspot, and changing a running one (twinfi_cli.services)."""

import unittest
import unittest.mock as mock
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from tests import documents
from tests.support import FakeShell
from tests.unit.service_helpers import IFACE, FakeStrategy, ServiceTestCase, make_state, running
from twinfi_cli import state as state_store
from twinfi_cli.config import model, store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import AlreadyRunning, HardwareError, PermissionDenied, SetupError, TwinfiError, UsageError
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.hw.interfaces import WifiInterface
from twinfi_cli.net import clients, ipv6
from twinfi_cli.net.strategies import StartContext, hostapd_ap, sharing
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.services import hotspot, lifecycle, live, overview
from twinfi_cli.state import HotspotState


class StartTests(ServiceTestCase):
    def test_starts_without_an_earlier_hotspots_records(self) -> None:
        # Left by a watcher that wrote after a stop had cleared them: not this hotspot's.
        state_store.save_usage({"aa:bb:cc:dd:ee:ff": {"counted": 5 * 10**9, "last": 0, "seconds": None}})
        state_store.save_idle_since(datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc))
        hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        self.assertEqual(state_store.load_usage(), {})
        self.assertIsNone(state_store.load_idle_since())

    def test_a_damaged_state_file_keeps_the_records(self) -> None:
        # It may be a hotspot that still runs: don't treat it as no hotspot at all.
        state_store.save_usage({"aa:bb:cc:dd:ee:ff": {"counted": 1, "last": 0, "seconds": None}})
        paths.STATE_PATH.write_text("{not json")
        with mock.patch.object(ipv6, "clean_up") as clean_up:
            lifecycle.reap_stale()
        self.assertNotEqual(state_store.load_usage(), {})
        clean_up.assert_not_called()

    def test_undoes_the_ipv6_sharing_a_killed_start_left(self) -> None:
        # Killed before its state was saved: whatever mode the next start uses, it's undone.
        with mock.patch.object(ipv6, "clean_up") as clean_up:
            lifecycle.reap_stale()
            clean_up.assert_called_once()
            state_store.save(make_state())
            with (
                mock.patch("twinfi_cli.net.strategies.for_state"),
                mock.patch.object(lifecycle, "is_alive", return_value=False),
            ):
                lifecycle.reap_stale()
            self.assertEqual(clean_up.call_count, 2)

    def test_a_dead_hotspot_leaves_no_filters_on_the_wifi_interface(self) -> None:
        for left in ({"paused": {"aa:bb:cc:dd:ee:ff": 45056}}, {"block_filters": {"aa:bb:cc:dd:ee:ff": 40960}}):
            state_store.save(make_state(**left))
            with (
                self.subTest(left),
                mock.patch("twinfi_cli.net.strategies.for_state"),
                mock.patch.object(lifecycle, "is_alive", return_value=False),
                mock.patch.object(state_store, "interface_exists", return_value=True),
                mock.patch("twinfi_cli.net.clients.clear_filters") as clear,
            ):
                lifecycle.reap_stale()
            clear.assert_called_once()

    def test_a_stop_of_one_hotspot_leaves_a_newer_one(self) -> None:
        state_store.save(make_state(started_at="2026-01-02T11:00:00+00:00"))
        self.assertIsNone(lifecycle.stop("2026-01-02T10:00:00+00:00"))
        self.assertIsNotNone(state_store.load())

    def test_stops_the_daemons_a_killed_start_left(self) -> None:
        # No state, so no method to ask: every method's leftovers, at start and at stop.
        with (
            mock.patch.object(sharing, "clean_up") as dnsmasq_left,
            mock.patch.object(hostapd_ap, "clean_up") as hostapd_left,
        ):
            lifecycle.reap_stale()
            self.assertIsNone(lifecycle.stop())
        self.assertEqual(dnsmasq_left.call_count, 2)
        self.assertEqual(hostapd_left.call_count, 2)

    def test_a_damaged_state_file_keeps_its_daemons(self) -> None:
        paths.ensure_run_dir()
        paths.STATE_PATH.write_text("{not json")
        with (
            mock.patch.object(sharing, "clean_up") as dnsmasq_left,
            mock.patch.object(hostapd_ap, "clean_up") as hostapd_left,
        ):
            lifecycle.reap_stale()
            self.assertIsNone(lifecycle.stop())
        dnsmasq_left.assert_not_called()
        hostapd_left.assert_not_called()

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
        with mock.patch.object(clients, "disconnect") as block:
            result = hotspot.start(hotspot.StartOptions(), [strategy])
        self.assertEqual(seen, [["aa:bb:cc:dd:ee:ff"]])
        block.assert_called_once_with(
            result.state, "aa:bb:cc:dd:ee:ff", block=True
        )  # not hostapd, which has a deny list

    def test_never_runs_a_hotspot_that_lets_blocked_devices_in(self) -> None:
        config = store.load()
        model.set_blocked(config, "AA:BB:CC:DD:EE:FF", True)
        store.save(config)
        with (
            mock.patch.object(clients, "disconnect", side_effect=SetupError("no flower")),
            mock.patch.object(clients, "clear_filters") as clear,
            self.assertRaises(TwinfiError) as ctx,
        ):
            hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])
        self.assertEqual(ctx.exception.hints, ["a: no flower"])
        clear.assert_called_once()  # on the WiFi interface itself, they would stay
        self.assertIsNone(state_store.load())

    def test_start_options_are_kept_for_resume(self) -> None:
        opts = hotspot.StartOptions(method="a", allow_disconnect=True)
        hotspot.start(opts, [FakeStrategy("a")])
        saved = running().start_options
        self.assertEqual(
            saved, {"method": "a", "interface": None, "allow_disconnect": True, "profile": "default", "wifi": "Home"}
        )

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
        with mock.patch.object(lifecycle, "is_alive", return_value=True):
            with self.assertRaises(AlreadyRunning):
                hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])

    def test_cleans_up_stale_state(self) -> None:
        state_store.save(make_state(method="hostapd"))
        stale = mock.Mock()
        with (
            mock.patch.object(lifecycle, "is_alive", return_value=False),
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
        with mock.patch("twinfi_cli.hw.capability.probe", return_value=no_ap):
            with self.assertRaises(HardwareError):
                hotspot.start(hotspot.StartOptions(), [FakeStrategy("a")])

    def test_wait_sta_used_when_requested(self) -> None:
        with mock.patch("twinfi_cli.hw.interfaces.wait_for_sta", return_value=None) as wait:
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

        with mock.patch("twinfi_cli.hw.interfaces.wait_for_sta", side_effect=wait):
            hotspot.start(hotspot.StartOptions(wait_sta=5), [FakeStrategy("a")])

    def test_a_stop_during_the_wait_holds(self) -> None:
        """After sleep or an update: `twinfi stop` found no hotspot yet, and must not be followed by one."""
        hotspot.request_stop()  # by the `stop --for-resume` before: it doesn't hold the start back

        def wait(*_: object) -> None:
            hotspot.request_stop()

        strategy = FakeStrategy("a")
        opts = hotspot.StartOptions(wait_sta=5, unattended=True)
        with mock.patch("twinfi_cli.hw.interfaces.wait_for_sta", side_effect=wait):
            with self.assertRaises(hotspot.StopRequested):
                hotspot.start(opts, [strategy])
        self.assertTrue(paths.STOP_REQUEST.exists())
        with mock.patch("twinfi_cli.hw.interfaces.wait_for_sta", return_value=None):
            hotspot.start(opts, [strategy])  # nobody stopped it meanwhile
        self.assertFalse(paths.STOP_REQUEST.exists())


class LiveChangeTests(ServiceTestCase):
    """Blocks and speed limits on a running hotspot, and saved in the profile."""

    def test_apply_blocklist(self) -> None:
        with mock.patch.object(lifecycle, "current", return_value=None):
            self.assertIsNone(hotspot.apply_blocklist(["aa:bb:cc:dd:ee:ff"]))
        st = make_state(method="hostapd", blocked=["11:22:33:44:55:66"])
        with (
            mock.patch.object(lifecycle, "current", return_value=st),
            mock.patch.object(clients, "disconnect", side_effect=SetupError("no")),
            mock.patch.object(clients, "unblock") as unblock,
        ):
            message = hotspot.apply_blocklist(["aa:bb:cc:dd:ee:ff"])
        self.assertIn("Couldn't block aa:bb:cc:dd:ee:ff", message or "")
        unblock.assert_called_once_with(st, "11:22:33:44:55:66")

    def test_apply_limits(self) -> None:
        with mock.patch.object(lifecycle, "current", return_value=None):
            self.assertIsNone(hotspot.apply_limits({"aa:bb:cc:dd:ee:ff": 500}))
        st = make_state(client_limits={"11:22:33:44:55:66": {"pref": 1, "kbps": 100}})
        with (
            mock.patch.object(lifecycle, "current", return_value=st),
            mock.patch.object(clients, "set_limit", side_effect=SetupError("no tc")),
            mock.patch.object(clients, "clear_limit") as clear,
        ):
            message = hotspot.apply_limits({"aa:bb:cc:dd:ee:ff": 500})
        self.assertIn("Couldn't limit aa:bb:cc:dd:ee:ff now", message or "")
        clear.assert_called_once_with(st, "11:22:33:44:55:66")
        with mock.patch.object(lifecycle, "current", return_value=make_state()):
            self.assertIsNone(hotspot.apply_limits(None))  # nothing to change

    def test_sync_paused(self) -> None:
        phone, tv = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        self.assertEqual(hotspot.sync_paused(), ([], [], {}))  # none runs
        config = store.load()
        model.set_paused(config, phone, True)
        model.set_downtime(config, tv, "21:00-07:00")
        store.save(config)
        state_store.save(make_state(paused={tv: 45056}))
        with (
            mock.patch.object(lifecycle, "is_alive", return_value=True),
            mock.patch.object(live, "local_now", return_value=datetime(2026, 1, 1, 12, 0)),
            mock.patch.object(clients, "pause", side_effect=lambda st, mac: st.paused.update({mac: 1})) as pause,
            mock.patch.object(clients, "resume", side_effect=lambda st, mac: st.paused.pop(mac)),
        ):
            self.assertEqual(hotspot.sync_paused(), ([phone], [tv], {}))
            pause.side_effect = SetupError("no flower")
            live.local_now.return_value = datetime(2026, 1, 1, 22, 0)  # type: ignore[attr-defined]
            self.assertEqual(hotspot.sync_paused(), ([], [], {tv: "no flower"}))
        saved = state_store.load()
        self.assertEqual(saved.paused if saved else None, {phone: 1})

    def test_apply_limits_keeps_a_capped_device_slow(self) -> None:
        st = make_state(capped=["aa:bb:cc:dd:ee:ff"], client_limits={"aa:bb:cc:dd:ee:ff": {"pref": 1, "kbps": 256}})
        with (
            mock.patch.object(lifecycle, "current", return_value=st),
            mock.patch.object(clients, "set_limit") as set_limit,
            mock.patch.object(clients, "clear_limit") as clear,
        ):
            self.assertIsNone(hotspot.apply_limits({"aa:bb:cc:dd:ee:ff": 9000}))  # still 256
            self.assertIsNone(hotspot.apply_limits(None))
        set_limit.assert_not_called()
        clear.assert_not_called()

    def test_apply_data_cap(self) -> None:
        phone, laptop = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        config = store.load()
        model.set_field(config, "client_limits", f"{laptop}=800")
        store.save(config)
        self.assertEqual(hotspot.apply_data_cap({phone}), ([], []))  # not running
        FakeShell().install(self)
        mock.patch.object(lifecycle, "is_alive", return_value=True).start()
        state_store.save(make_state())
        self.assertEqual(hotspot.apply_data_cap({phone, laptop}), ([laptop, phone], []))
        st = state_store.load()
        assert st is not None
        self.assertEqual(st.capped, [laptop, phone])
        self.assertEqual({mac: r["kbps"] for mac, r in st.client_limits.items()}, {phone: 256, laptop: 256})
        # The cap was raised: they get their own limits back.
        self.assertEqual(hotspot.apply_data_cap(set()), ([], [laptop, phone]))
        st = state_store.load()
        assert st is not None
        self.assertEqual((st.capped, {mac: r["kbps"] for mac, r in st.client_limits.items()}), ([], {laptop: 800}))

    def test_a_device_that_cant_be_slowed_is_tried_again(self) -> None:
        FakeShell().on("tc", "filter", "add", rc=2, stderr="unknown filter flower").install(self)
        mock.patch.object(lifecycle, "is_alive", return_value=True).start()
        state_store.save(make_state())
        self.assertEqual(hotspot.apply_data_cap({"aa:bb:cc:dd:ee:ff"}), ([], []))
        st = state_store.load()
        self.assertEqual(st.capped if st else None, [])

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


class InterfaceSelectionTests(ServiceTestCase):
    def test_prefers_connected(self) -> None:
        idle = WifiInterface("wlan9", "bb", "phy1", "managed", "UP", None)
        with mock.patch("twinfi_cli.hw.interfaces.client_interfaces", return_value=[idle, IFACE]):
            self.assertEqual(hotspot.select_interface(None, None).name, "wlo1")

    def test_configured_missing(self) -> None:
        with self.assertRaises(UsageError):
            hotspot.select_interface("wlx1", None)

    def test_override_and_none(self) -> None:
        self.assertEqual(hotspot.select_interface("zzz", "wlo1").name, "wlo1")
        with mock.patch("twinfi_cli.hw.interfaces.client_interfaces", return_value=[]):
            with self.assertRaises(HardwareError):
                hotspot.select_interface(None, None)


class DataUsedTests(unittest.TestCase):
    def test_counted_and_connected_together(self) -> None:
        phone, laptop = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        self.assertIsNone(overview.data_used({}, []))
        self.assertIsNone(overview.data_used({}, [documents.client(phone)]))  # the driver doesn't say
        self.assertEqual(overview.data_used({}, [documents.client(phone, used_bytes=500)]), 500)
        # The watcher's count, also of devices gone, with a higher figure of a connected one.
        connected = [documents.client(phone, used_bytes=900)]
        self.assertEqual(overview.data_used({phone: 700, laptop: 50}, connected), 950)


class CapUsageTests(ServiceTestCase):
    """What counts against each device's data cap, as `twinfi status` reports it."""

    PHONE, LAPTOP, TV = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66", "12:34:56:78:9a:bc"

    def caps(
        self, data_cap: Optional[int] = None, own: Optional[Dict[str, int]] = None, period: str = "session"
    ) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
        config = store.load()
        config["data_cap"], config["client_caps"], config["data_cap_period"] = data_cap, own, period
        found = [clients.Client(self.PHONE, used_bytes=900), clients.Client(self.LAPTOP, used_bytes=500)]
        found.append(clients.Client(self.TV))  # the driver doesn't say
        overview.count_caps(config, make_state(), found)
        return {c.mac: (c.cap_bytes, c.cap_used_bytes) for c in found}

    def test_no_cap(self) -> None:
        self.assertEqual(set(self.caps().values()), {(None, None)})

    def total(self, period: str = "session") -> Tuple[Optional[int], Optional[int]]:
        config = store.load()
        config["total_cap"], config["data_cap_period"] = 5, period
        connected = [documents.client(self.PHONE, used_bytes=900)]
        return overview.total_cap(config, make_state(), {self.PHONE: 700, self.LAPTOP: 50}, connected)

    def test_all_devices_together(self) -> None:
        self.assertEqual(overview.total_cap(store.load(), make_state(), {}, []), (None, None))
        self.assertEqual(self.total(), (5_000_000, 950))
        self.assertEqual(self.total("daily"), (5_000_000, None))  # no watcher noted the day
        today = datetime.now().astimezone().date().isoformat()
        state_store.save_cap_day({"day": today, "base": {self.PHONE: 600, self.LAPTOP: 50}})
        self.assertEqual(self.total("daily"), (5_000_000, 300))

    def test_the_profiles_cap_and_a_devices_own(self) -> None:
        caps = self.caps(2, {self.PHONE: 5, self.LAPTOP: 0})
        self.assertEqual(caps[self.PHONE], (5_000_000, 900))
        self.assertEqual(caps[self.LAPTOP], (None, None))  # 0: no cap for it
        self.assertEqual(caps[self.TV], (2_000_000, None))

    def test_a_daily_cap_counts_from_midnight(self) -> None:
        self.assertEqual(self.caps(2, period="daily")[self.PHONE], (2_000_000, None))  # no watcher noted the day
        today = datetime.now().astimezone().date()
        state_store.save_cap_day({"day": today.isoformat(), "base": {self.PHONE: 600}})
        caps = self.caps(2, period="daily")
        self.assertEqual((caps[self.PHONE][1], caps[self.LAPTOP][1]), (300, 500))

    def test_a_daily_cap_around_midnight(self) -> None:
        state_store.save_cap_day({"day": "2026-01-01", "base": {}})
        for clock, used in (("02T00:00:10", 0), ("02T09:00:00", None), ("03T00:00:10", None)):
            # Just past midnight the watcher is about to note the day; later on, none runs.
            now = datetime.fromisoformat(f"2026-01-{clock}+00:00")
            with mock.patch.object(overview, "_now", return_value=now), self.subTest(clock):
                self.assertEqual(self.caps(2, period="daily")[self.PHONE][1], used)


class StopStatusTests(ServiceTestCase):
    def test_stop(self) -> None:
        with mock.patch.object(ipv6, "clean_up") as clean_up:
            self.assertIsNone(hotspot.stop())
        clean_up.assert_called_once()  # no hotspot, but a killed start's IPv6 sharing may be left
        paths.STATE_PATH.write_text("{not json")  # may be a hotspot that still runs
        with mock.patch.object(ipv6, "clean_up") as clean_up:
            self.assertIsNone(hotspot.stop())
        clean_up.assert_not_called()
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
            mock.patch("twinfi_cli.net.iface.is_broadcasting", return_value=True),
            mock.patch("twinfi_cli.net.strategies.HostapdStrategy.daemons_running", return_value=True),
        ):
            self.assertTrue(hotspot.is_alive(st))
            self.assertTrue(hotspot.is_alive(make_state(method="nmcli")))
        with mock.patch("twinfi_cli.net.iface.is_broadcasting", return_value=False):
            self.assertFalse(hotspot.is_alive(st))

    def test_status_payload(self) -> None:
        state_store.save(make_state())
        with (
            mock.patch.object(lifecycle, "is_alive", return_value=True),
            mock.patch("twinfi_cli.net.clients.list_clients", return_value=[]),
            mock.patch("twinfi_cli.hw.interfaces.list_wifi_interfaces", return_value=[IFACE]),
        ):
            data = hotspot.status()
            self.assertTrue(data["active"])
            hotspot_json = data["hotspot"]
            self.assertEqual(hotspot_json["ssid"] if hotspot_json else None, "S")
            self.assertEqual(data["interfaces"][0]["connected_ssid"], "Home")
            self.assertEqual(hotspot.with_running_state("x").ssid, "S")
        with (
            mock.patch.object(lifecycle, "is_alive", return_value=False),
            mock.patch("twinfi_cli.hw.interfaces.list_wifi_interfaces", return_value=[]),
        ):
            data = hotspot.status()
            self.assertTrue(data["stale"])
            with self.assertRaises(TwinfiError):
                hotspot.with_running_state("x")

    def test_idle_stop_time(self) -> None:
        st = make_state(profile="default")
        config = store.load()
        self.assertIsNone(overview.idle_stop_at(st, config))  # idle_stop off
        model.set_field(config, "idle_stop", "30")
        self.assertIsNone(overview.idle_stop_at(st, config))  # no idle time recorded: a device is there
        state_store.save_idle_since(datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(overview.idle_stop_at(st, config), "2026-01-02T10:30:00+00:00")
        state_store.clear()  # a stop
        self.assertIsNone(state_store.load_idle_since())
        paths.IDLE_SINCE.write_text("2026-01-02T10:00:00\n")  # no time zone: not one the watcher wrote
        self.assertIsNone(state_store.load_idle_since())
