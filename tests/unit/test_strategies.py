import unittest
import unittest.mock as mock
from typing import Callable, List, Optional, Sequence, Tuple, cast

from tests.support import FakeBus, FakeShell, FakeWpaSupplicant, isolate_paths
from twinfi_cli.config import validate
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError, UsageError
from twinfi_cli.hw.bands import BandCapability
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.hw.interfaces import WifiInterface
from twinfi_cli.net import dnsmasq, hostapd, ipv6, networkd, nm, strategies, supervisor, wpa
from twinfi_cli.net.channels import Channel
from twinfi_cli.net.strategies import hostapd_ap, p2p_group, sharing
from twinfi_cli.net.strategies.base import DeviceRules
from twinfi_cli.net.supervisor import Daemon
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.state import HotspotState


def ctx(
    ap_sta: bool = True, supports_ap: bool = True, sta_ssid: Optional[str] = "Home", allow: bool = False
) -> strategies.StartContext:
    cap = HardwareCapability("wlo1", "phy0", supports_ap, True, ap_sta, True, 1, two_stations=True)
    return strategies.StartContext(
        base=WifiInterface("wlo1", "aa", "phy0", "managed", "UP", sta_ssid),
        capability=cap,
        ssid="Cafe",
        password="secret123",
        channel=Channel(6, "bg"),
        country="IN",
        sta_ssid=sta_ssid,
        allow_disconnect=allow,
    )


def wide_ctx(width: str = "wide") -> strategies.StartContext:
    """A Wi-Fi 6 card on 5 GHz channel 149 with room for 80 MHz."""
    c = ctx()
    c.width = width
    c.channel = Channel(149, "a")
    c.capability.ap_frequencies = [5745, 5765, 5785, 5805]
    c.capability.bands = {"a": BandCapability(ht40=True, short_gi=(20, 40, 80), vht=True, he=True, he80=True)}
    return c


class FakeSup:
    """A supervisor that runs nothing: ``on_start`` stands in for a daemon's
    side effects, ``alive`` says whether a daemon is still running."""

    kind = "fake"

    def __init__(self) -> None:
        self.started: List[str] = []
        self.stopped: List[str] = []
        self.on_start: Callable[[], object] = lambda: None
        self.alive: Callable[[], bool] = lambda: True

    def start(self, d: Daemon) -> None:
        self.started.append(d.name)
        self.on_start()

    def stop(self, d: Daemon) -> None:
        self.stopped.append(d.name)

    def running(self, d: Daemon) -> bool:
        return self.alive()

    def logs(self, d: Daemon) -> str:
        return "hostapd: nl80211 driver init failed\nmore"


def ap_mode_shell(
    testcase: unittest.TestCase, tools: Sequence[str] = ("hostapd", "dnsmasq", "nmcli", "iptables"), ap_up: bool = True
) -> FakeShell:
    sh = FakeShell(tools)
    # A freshly created AP vif is "type AP" either way; only a running AP has an SSID.
    up_info = "Interface x\n\tssid Cafe\n\ttype AP\n"
    sh.on("iw", "dev", "wlo1_ap", "info", stdout=up_info if ap_up else "Interface x\n\ttype AP\n")
    sh.on("iw", "dev", "wlo1", "info", stdout=up_info)
    sh.on("hostapd_cli", stdout="state=ENABLED\n" if ap_up else "state=DISABLED\n")
    sh.on("nmcli", "-g", "GENERAL.STATE", stdout="30 (disconnected)")
    sh.on("ip", "-4", "-o", "addr", "show", stdout="3: wlo1 inet 192.168.42.7/24 brd x")

    def add_iface(argv: List[str]) -> shell.Result:
        (paths.SYSFS_NET / argv[5]).mkdir(exist_ok=True)
        return shell.Result(argv, 0, "", "")

    def del_iface(argv: List[str]) -> shell.Result:
        path = paths.SYSFS_NET / argv[2]
        if path.exists():
            path.rmdir()
        return shell.Result(argv, 0, "", "")

    sh.on("iw", "dev", "wlo1", "interface", "add", fn=add_iface)
    sh.on("iw", "dev", "wlo1_ap", "del", fn=del_iface)
    return sh.install(testcase)


class MethodNamesTests(unittest.TestCase):
    def test_the_method_setting_offers_each_strategy(self) -> None:
        # `twinfi config --set method=`, `start --method` and the app's Method row all use these.
        self.assertEqual(validate.METHODS, ("auto", *(s.name for s in strategies.STRATEGIES)))


class AvailabilityTests(unittest.TestCase):
    def test_reasons(self) -> None:
        FakeShell(["nmcli"]).install(self)
        self.assertIn("not installed", strategies.HostapdStrategy().unavailable(ctx()) or "")
        self.assertIn("cannot run", strategies.HostapdStrategy().unavailable(ctx(ap_sta=False)) or "")
        self.assertIsNone(strategies.NmVirtualStrategy().unavailable(ctx()))
        self.assertIn("cannot run", strategies.NmVirtualStrategy().unavailable(ctx(ap_sta=False)) or "")
        self.assertIn("--allow-disconnect", strategies.NmSingleStrategy().unavailable(ctx()) or "")
        self.assertIsNone(strategies.NmSingleStrategy().unavailable(ctx(allow=True)))
        self.assertIsNone(strategies.NmSingleStrategy().unavailable(ctx(sta_ssid=None)))
        self.assertIn("AP mode", strategies.NmSingleStrategy().unavailable(ctx(supports_ap=False)) or "")

    def test_networkmanager_refuses_an_allowlist(self) -> None:
        FakeShell(["nmcli"]).install(self)
        c = ctx(allow=True)
        c.allowed_macs = ["aa:bb:cc:dd:ee:ff"]
        for strategy in (strategies.NmVirtualStrategy(), strategies.NmSingleStrategy()):
            self.assertIn("allowed_macs needs hostapd", strategy.unavailable(c) or "")

    def test_unusable_wifi_channel_leaves_only_the_disconnecting_method(self) -> None:
        FakeShell(["hostapd", "dnsmasq", "nmcli"]).install(self)
        c = ctx(allow=True)
        c.sta_channel_usable = False
        self.assertIn("can't host", strategies.HostapdStrategy().unavailable(c) or "")
        self.assertIn("can't host", strategies.NmVirtualStrategy().unavailable(c) or "")
        self.assertIsNone(strategies.NmSingleStrategy().unavailable(c))

    def test_networkmanagers_virtual_hotspot_needs_a_card_with_two_stations(self) -> None:
        """NetworkManager makes the interface it adopts a station, and only then an access point."""
        FakeShell(["nmcli"]).install(self)
        one = ctx()
        one.capability.two_stations = False
        self.assertIn("allows only one", strategies.NmVirtualStrategy().unavailable(one) or "")
        self.assertIsNone(strategies.NmSingleStrategy().unavailable(ctx(allow=True)))  # the card's own station
        one.capability.two_stations = True
        self.assertIsNone(strategies.NmVirtualStrategy().unavailable(one))

    def test_wifi_direct_needs_the_card_dnsmasq_and_wpa_supplicant(self) -> None:
        isolate_paths(self)
        FakeShell(["dnsmasq"]).install(self)
        c = ctx()
        self.assertIn("own", strategies.P2pStrategy().unavailable(c) or "")
        c.capability.p2p_go_own_channel = True
        self.assertIn("wpa_supplicant", strategies.P2pStrategy().unavailable(c) or "")
        FakeWpaSupplicant(paths.WPA_CTRL_DIR / "p2p-dev-wlo1").install(self)
        self.assertIsNone(strategies.P2pStrategy().unavailable(c))
        with mock.patch("twinfi_cli.core.shell.which", return_value=None):
            self.assertEqual(strategies.P2pStrategy().unavailable(c), "dnsmasq not installed")
        c.allowed_macs = ["aa:bb:cc:dd:ee:ff"]
        self.assertIn("allowed_macs needs hostapd", strategies.P2pStrategy().unavailable(c) or "")

    def test_a_blocklist_works_with_every_method(self) -> None:
        c = ctx(allow=True)
        c.blocked = ["aa:bb:cc:dd:ee:ff"]
        for strategy in (strategies.P2pStrategy(), strategies.NmVirtualStrategy(), strategies.NmSingleStrategy()):
            self.assertNotIn("blocked", strategy.unavailable(c) or "")

    def test_isolate_needs_hostapd_or_a_recent_networkmanager(self) -> None:
        isolate_paths(self)
        c = ctx(allow=True)
        c.isolate = True
        c.capability.p2p_go_own_channel = True
        self.assertIn("isolate needs hostapd", strategies.P2pStrategy().unavailable(c) or "")
        sh = FakeShell(["nmcli"]).on("nmcli", "--version", stdout="nmcli tool, version 1.26.0\n").install(self)
        for strategy in (strategies.NmVirtualStrategy(), strategies.NmSingleStrategy()):
            self.assertIn("version 1.28", strategy.unavailable(c) or "")
        sh.on("nmcli", "--version", stdout="nmcli tool, version 1.30.2\n")
        for strategy in (strategies.NmVirtualStrategy(), strategies.NmSingleStrategy()):
            self.assertIsNone(strategy.unavailable(c))

    def test_without_nmcli(self) -> None:
        FakeShell([]).install(self)
        self.assertIn("nmcli", strategies.NmVirtualStrategy().unavailable(ctx()) or "")
        self.assertIn("nmcli", strategies.NmSingleStrategy().unavailable(ctx(allow=True)) or "")

    def test_candidates(self) -> None:
        self.assertEqual([s.name for s in strategies.candidates("auto")], ["hostapd", "nmcli", "p2p", "nmcli-single"])
        self.assertEqual([s.name for s in strategies.candidates("nmcli")], ["nmcli"])
        with self.assertRaises(UsageError):
            strategies.candidates("magic")

    def test_for_state_legacy_name(self) -> None:
        st = mock.Mock(method="nmcli-force")
        self.assertIsInstance(strategies.for_state(st), strategies.NmSingleStrategy)


class HostapdStrategyTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.sup = FakeSup()
        patcher = mock.patch("twinfi_cli.net.supervisor.get", return_value=self.sup)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_start_builds_everything_and_stop_undoes_it(self) -> None:
        sh = ap_mode_shell(self)
        with Transaction() as tx:
            state = strategies.HostapdStrategy().start(ctx(), tx)
            tx.commit()
        self.assertEqual(state.subnet, "10.42.42.0/24")  # 192.168.42.0/24 is taken upstream
        self.assertEqual(state.gateway, "10.42.42.1")
        self.assertEqual(state.firewall["backend"], "iptables")
        self.assertEqual(self.sup.started, ["hostapd", "dnsmasq"])
        conf = paths.HOSTAPD_CONF.read_text()
        self.assertIn("country_code=IN", conf)
        self.assertEqual(oct(paths.HOSTAPD_CONF.stat().st_mode & 0o777), "0o600")
        self.assertIn("listen-address=10.42.42.1", paths.DNSMASQ_CONF.read_text())
        self.assertTrue(sh.called("nmcli", "device", "set", "wlo1_ap", "managed", "no"))
        nm_conf = paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf"
        self.assertIn("interface-name:wlo1_ap", nm_conf.read_text())
        self.assertLess(
            sh.calls.index(["nmcli", "general", "reload", "conf"]),
            sh.calls.index(["iw", "dev", "wlo1", "interface", "add", "wlo1_ap", "type", "__ap"]),
        )
        self.assertIn("Name=wlo1_ap\n", networkd.conf_path().read_text())
        self.assertLess(
            sh.calls.index(["networkctl", "reload"]),
            sh.calls.index(["iw", "dev", "wlo1", "interface", "add", "wlo1_ap", "type", "__ap"]),
        )
        self.assertTrue(sh.called("ip", "addr", "add", "10.42.42.1/24", "dev", "wlo1_ap"))

        strategies.HostapdStrategy().stop(state)
        self.assertEqual(self.sup.stopped, ["dnsmasq", "hostapd"])
        self.assertFalse((paths.SYSFS_NET / "wlo1_ap").exists())
        self.assertFalse(paths.HOSTAPD_CONF.exists())
        self.assertFalse(nm_conf.exists())
        self.assertFalse(networkd.conf_path().exists())
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def ipv6_shell(self, uplink: bool = True) -> FakeShell:
        sh = ap_mode_shell(self, tools=("hostapd", "dnsmasq", "nmcli", "iptables", "ip6tables"))
        if uplink:
            route = f"{ipv6.PROBE} from :: via fe80::1 dev wlo1 proto ra src 2001:db8::5 metric 600\n"
            sh.on("ip", "-6", "route", "get", ipv6.PROBE, stdout=route)
        return sh

    def start_ipv6(self) -> HotspotState:
        c = ctx()
        c.ipv6 = True
        with Transaction() as tx:
            state = strategies.HostapdStrategy().start(c, tx)
            tx.commit()
        return state

    def test_ipv6_for_devices(self) -> None:
        sh = self.ipv6_shell()
        state = self.start_ipv6()
        prefix = state.ipv6.get("prefix", "")
        self.assertTrue(prefix.startswith("fd") and prefix.endswith("::/64"))
        conf = paths.DNSMASQ_CONF.read_text()
        self.assertIn("enable-ra\n", conf)
        self.assertIn(f"listen-address={state.ipv6.get('gateway')}\n", conf)
        self.assertTrue(sh.matching("ip6tables", "-w", "-t", "nat", "-I", "POSTROUTING"))
        # Shared before dnsmasq starts advertising it: devices never get a route that leads nowhere.
        ip6 = sh.calls.index(next(iter(sh.matching("ip6tables"))))
        self.assertLess(ip6, sh.calls.index(next(iter(sh.matching("ip", "-6", "addr", "replace")))))
        strategies.HostapdStrategy().stop(state)
        self.assertTrue(sh.matching("ip6tables", "-w", "-t", "nat", "-D", "POSTROUTING"))
        self.assertEqual(paths.IPV6_CONF.joinpath("all", "forwarding").read_text().strip(), "0")

    def test_an_ipv4_start_clears_what_a_crashed_ipv6_one_left(self) -> None:
        sh = self.ipv6_shell()
        ipv6.share("wlo1_ap", ipv6.machine_prefix())  # then killed before its state was saved
        with Transaction() as tx:
            strategies.HostapdStrategy().start(ctx(), tx)
            tx.commit()
        self.assertEqual(paths.IPV6_CONF.joinpath("all", "forwarding").read_text().strip(), "0")
        self.assertTrue(sh.matching("ip6tables", "-w", "-t", "nat", "-D", "POSTROUTING"))

    def test_ipv6_without_an_ipv6_connection(self) -> None:
        sh = self.ipv6_shell(uplink=False)
        state = self.start_ipv6()
        self.assertEqual(state.ipv6, {})
        self.assertNotIn("enable-ra", paths.DNSMASQ_CONF.read_text())
        self.assertFalse(sh.matching("ip6tables"))
        self.assertTrue(any("no IPv6" in note for note in state.notes))

    def test_ipv6_that_cant_be_set_up_leaves_ipv4(self) -> None:
        sh = self.ipv6_shell()
        sh.on("ip6tables", "-w", "-t", "nat", "-I", rc=1, stderr="can't initialize ip6tables table `nat'")
        state = self.start_ipv6()
        self.assertEqual(state.ipv6, {})
        self.assertEqual(state.gateway, "10.42.42.1")
        self.assertNotIn("enable-ra", paths.DNSMASQ_CONF.read_text())
        self.assertTrue(any("IPv6" in note and "nat" in note for note in state.notes))

    def test_a_failed_start_takes_ipv6_back(self) -> None:
        sh = self.ipv6_shell()

        def dnsmasq_fails() -> None:
            if self.sup.started[-1] == "dnsmasq":
                raise SetupError("dnsmasq: failed to bind DHCP server socket")

        self.sup.on_start = dnsmasq_fails
        with self.assertRaises(SetupError):
            self.start_ipv6()
        self.assertTrue(sh.matching("ip6tables", "-w", "-t", "nat", "-D", "POSTROUTING"))
        self.assertEqual(paths.IPV6_CONF.joinpath("all", "forwarding").read_text().strip(), "0")

    def test_dnsmasq_that_ends_at_once_is_no_hotspot(self) -> None:
        """systemd-run says nothing of it, and systemd would go on restarting it."""
        ap_mode_shell(self)
        self.sup.kind = "systemd"
        self.sup.alive = lambda: self.sup.started[-1] != "dnsmasq"
        with self.assertRaises(SetupError) as failed, Transaction() as tx:
            strategies.HostapdStrategy().start(ctx(), tx)
        self.assertIn("dnsmasq", failed.exception.message)
        self.assertEqual(failed.exception.hints, ["hostapd: nl80211 driver init failed", "more"])
        self.assertEqual(self.sup.stopped, ["dnsmasq", "hostapd"])

    def test_a_denied_hostapd_names_selinux(self) -> None:
        ap_mode_shell(self, ap_up=False)
        paths.SELINUX_DIR.mkdir()
        (paths.SELINUX_DIR / "enforce").write_text("1")
        self.sup.kind = "systemd"
        self.sup.alive = lambda: False
        denied = "Could not open configuration file '/run/twinfi/hostapd.conf' for reading."
        with (
            mock.patch.object(self.sup, "logs", return_value=denied),
            self.assertRaises(SetupError) as failed,
            Transaction() as tx,
        ):
            strategies.HostapdStrategy().start(ctx(), tx)
        self.assertIn("did not start broadcasting on wlo1_ap. SELinux", failed.exception.message)

    def test_new_settings_that_dnsmasq_cant_run_with(self) -> None:
        """It is started again for them; a hotspot left without it must not count as changed."""
        ap_mode_shell(self)
        with Transaction() as tx:
            state = strategies.HostapdStrategy().start(ctx(), tx)
            tx.commit()
        self.sup.kind = "systemd"
        self.sup.alive = lambda: False
        with self.assertRaises(SetupError):
            sharing.update_dnsmasq(state, DeviceRules())

    def test_dnsmasq_is_waited_for_until_it_answers(self) -> None:
        ap_mode_shell(self)
        self.sup.kind = "systemd"
        with (
            mock.patch("twinfi_cli.net.ports.answers_at", side_effect=[False, True]) as asked,
            mock.patch("twinfi_cli.net.dnsmasq.time.sleep"),
            Transaction() as tx,
        ):
            state = strategies.HostapdStrategy().start(ctx(), tx)
            tx.commit()
        self.assertEqual(asked.call_args_list, [mock.call(state.gateway, 53)] * 2)

    def test_dnsmasq_that_runs_unseen_is_believed(self) -> None:
        daemon = sharing.dnsmasq_daemon()
        self.sup.kind = "systemd"
        with mock.patch("twinfi_cli.net.dnsmasq.time.monotonic", side_effect=[0, 100]):
            dnsmasq.start(cast(supervisor.Supervisor, self.sup), daemon, "192.168.42.1")
        self.assertEqual(self.sup.started, ["dnsmasq"])

    def test_allowlist_and_hidden(self) -> None:
        ap_mode_shell(self)
        c = ctx()
        c.hidden, c.allowed_macs = True, ["aa:bb:cc:dd:ee:ff"]
        with Transaction() as tx:
            state = strategies.HostapdStrategy().start(c, tx)
            tx.commit()
        conf = paths.HOSTAPD_CONF.read_text()
        self.assertIn("ignore_broadcast_ssid=1", conf)
        self.assertIn(f"accept_mac_file={paths.HOSTAPD_ACCEPT}", conf)
        self.assertEqual(paths.HOSTAPD_ACCEPT.read_text(), "aa:bb:cc:dd:ee:ff\n")
        self.assertEqual(state.allowed_macs, ["aa:bb:cc:dd:ee:ff"])
        strategies.HostapdStrategy().stop(state)
        self.assertFalse(paths.HOSTAPD_ACCEPT.exists())

    def test_devices_blocked_before_a_restart_stay_blocked(self) -> None:
        ap_mode_shell(self)
        c = ctx()
        c.allowed_macs, c.blocked = ["aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"], ["11:22:33:44:55:66"]
        with Transaction() as tx:
            state = strategies.HostapdStrategy().start(c, tx)
            tx.commit()
        conf = paths.HOSTAPD_CONF.read_text()
        self.assertIn(f"deny_mac_file={paths.HOSTAPD_DENY}", conf)
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), "11:22:33:44:55:66\n")
        # hostapd lets in anyone on the accept list, so a blocked device must leave it.
        self.assertEqual(paths.HOSTAPD_ACCEPT.read_text(), "aa:bb:cc:dd:ee:ff\n")
        self.assertEqual(state.blocked, ["11:22:33:44:55:66"])
        self.assertEqual(state.allowed_macs, c.allowed_macs)
        strategies.HostapdStrategy().stop(state)
        self.assertFalse(paths.HOSTAPD_DENY.exists())

    def test_hostapd_not_coming_up_rolls_back(self) -> None:
        ap_mode_shell(self, ap_up=False)
        with mock.patch("twinfi_cli.net.hostapd.wait_enabled", return_value=False):
            with self.assertRaises(SetupError) as raised:
                with Transaction() as tx:
                    strategies.HostapdStrategy().start(ctx(), tx)
        self.assertIn("nl80211", " ".join(raised.exception.hints))
        self.assertEqual(self.sup.stopped, ["hostapd"])
        self.assertFalse((paths.SYSFS_NET / "wlo1_ap").exists())
        self.assertFalse(paths.HOSTAPD_CONF.exists())

    def test_failed_sharing_removes_the_leases(self) -> None:
        ap_mode_shell(self)
        # dnsmasq is up and has handed out a lease when the NAT rules fail.
        self.sup.on_start = lambda: paths.DNSMASQ_LEASES.write_text("0 aa:bb:cc:dd:ee:ff 10.42.42.10 phone *\n")
        with mock.patch("twinfi_cli.net.firewall.apply", side_effect=SetupError("no iptables")):
            with self.assertRaises(SetupError):
                with Transaction() as tx:
                    strategies.HostapdStrategy().start(ctx(), tx)
        self.assertFalse(paths.DNSMASQ_LEASES.exists())
        self.assertFalse(paths.DNSMASQ_CONF.exists())

    def start_wide(
        self,
        enabled: Callable[[str], bool],
        status: str = "state=ENABLED\nchannel=149\n",
        width: str = "wide",
        **changes: object,
    ) -> HotspotState:
        """Start on a Wi-Fi 6 card; ``enabled(conf)`` says whether hostapd comes up with that config."""
        sh = ap_mode_shell(self)
        sh.on("hostapd_cli", stdout=status)
        sh.on(
            "iw", "dev", "wlo1_ap", "info", stdout="Interface x\n\tssid Cafe\n\ttype AP\n\tchannel 149, width: 80 MHz\n"
        )
        self.tried: List[str] = []

        def wait(ap: str, timeout: float = 10.0, alive: Optional[Callable[[], bool]] = None) -> bool:
            self.tried.append(paths.HOSTAPD_CONF.read_text())
            return enabled(self.tried[-1])

        c = wide_ctx(width)
        for name, value in changes.items():
            setattr(c, name, value)
        with mock.patch("twinfi_cli.net.hostapd.wait_enabled", wait), Transaction() as tx:
            state = strategies.HostapdStrategy().start(c, tx)
            tx.commit()
        return state

    def test_uses_80mhz_wifi6_when_it_works(self) -> None:
        state = self.start_wide(lambda conf: True)
        self.assertEqual(len(self.tried), 1)
        self.assertIn("he_oper_chwidth=1", self.tried[0])
        self.assertEqual(state.width, 80)
        self.assertTrue(state.fast)
        self.assertIn("Speed: 80 MHz wide channel, Wi-Fi 6.", state.notes)

    def test_steps_down_when_hostapd_lacks_wifi6(self) -> None:
        state = self.start_wide(lambda conf: "ieee80211ax" not in conf)
        self.assertEqual(len(self.tried), 2)
        self.assertIn("vht_oper_chwidth=1", paths.HOSTAPD_CONF.read_text())
        self.assertFalse(any("Wi-Fi 6." in n for n in state.notes))

    def test_steps_down_to_plain_20mhz(self) -> None:
        self.assertFalse(self.start_wide(lambda conf: "ht_capab" not in conf).fast)
        self.assertEqual(len(self.tried), 3)
        self.assertNotIn("oper_chwidth", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(self.sup.started, ["hostapd"] * 3 + ["dnsmasq"])

    def test_unproven_card_keeps_20mhz_and_says_how_to_try(self) -> None:
        state = self.start_wide(lambda conf: True, width="auto")
        self.assertNotIn("ht_capab", self.tried[0])
        self.assertFalse(state.fast)
        self.assertTrue(any("set width to wide" in n for n in state.notes))

    def test_width_20_is_the_plain_config_without_advice(self) -> None:
        state = self.start_wide(lambda conf: True, width="20")
        self.assertEqual(len(self.tried), 1)
        self.assertNotIn("ht_capab", self.tried[0])
        self.assertFalse(any("set width" in n for n in state.notes))

    def test_out_of_time_for_fast_attempts(self) -> None:
        self.start_wide(lambda conf: True, fast_until=0.0)
        self.assertEqual(len(self.tried), 1)
        self.assertNotIn("ht_capab", self.tried[0])

    def test_refuses_a_wide_channel_that_moved_the_hotspot(self) -> None:
        # hostapd may swap the two halves of a 40 MHz channel; the WiFi's channel must be kept.
        self.start_wide(lambda conf: True, status="state=ENABLED\nchannel=153\n")
        self.assertNotIn("HT40", paths.HOSTAPD_CONF.read_text())

    def test_all_modes_failing_rolls_back(self) -> None:
        with self.assertRaises(SetupError):
            self.start_wide(lambda conf: False)
        self.assertFalse(paths.HOSTAPD_CONF.exists())
        self.assertFalse((paths.SYSFS_NET / "wlo1_ap").exists())

    def test_offers_wpa3_and_steps_down_to_wpa2_only_last(self) -> None:
        state = self.start_wide(lambda conf: True)
        self.assertEqual(state.security, "wpa2/wpa3")
        self.assertIn("SAE", self.tried[0])
        # Every radio mode is tried with WPA3 before WPA3 is given up, with the plainest one.
        # A hostapd that can't do WPA3 exits.
        self.sup.alive = lambda: "SAE" not in paths.HOSTAPD_CONF.read_text()
        state = self.start_wide(lambda conf: "SAE" not in conf)
        self.assertEqual(len(self.tried), 4)
        self.assertNotIn("SAE", self.tried[-1])
        self.assertNotIn("ht_capab", self.tried[-1])
        self.assertEqual(state.security, "wpa2")
        self.assertTrue(any("set security to wpa2" in n for n in state.notes))

    def test_no_wpa2_retry_while_hostapd_still_runs(self) -> None:
        # hostapd stayed up but never broadcast: WPA3 wasn't the problem.
        with self.assertRaises(SetupError):
            self.start_wide(lambda conf: False)
        self.assertEqual(len(self.tried), 3)
        self.assertTrue(all("SAE" in conf for conf in self.tried))

    def test_a_raw_key_means_wpa2_only(self) -> None:
        state = self.start_wide(lambda conf: True, password="ab" * 32)
        self.assertEqual(state.security, "wpa2")
        self.assertTrue(any("64-digit hex key" in n for n in state.notes))

    def test_no_wait_for_a_hostapd_that_exited_over_wpa3(self) -> None:
        # Under systemd, hostapd reads its config after systemd-run returns.
        sh = ap_mode_shell(self)

        def no_sae() -> bool:
            return "SAE" not in paths.HOSTAPD_CONF.read_text()

        sh.on(
            "hostapd_cli",
            fn=lambda argv: shell.Result(argv, 0, f"state={'ENABLED' if no_sae() else 'DISABLED'}\n", ""),
        )
        self.sup.kind = "systemd"
        self.sup.alive = no_sae
        with (
            mock.patch("twinfi_cli.net.hostapd.time.sleep") as sleep,
            mock.patch("twinfi_cli.net.ports.answers_at", return_value=True),
            Transaction() as tx,
        ):
            state = strategies.HostapdStrategy().start(ctx(), tx)
            tx.commit()
        sleep.assert_not_called()
        self.assertEqual(state.security, "wpa2")

    def test_wpa2_only_setting_makes_one_attempt_per_mode(self) -> None:
        with self.assertRaises(SetupError):
            self.start_wide(lambda conf: False, security="wpa2")
        self.assertEqual(len(self.tried), 3)
        self.assertFalse(any("SAE" in conf for conf in self.tried))

    def test_wait_gives_up_early_when_hostapd_exited(self) -> None:
        ap_mode_shell(self, ap_up=False)
        with mock.patch("twinfi_cli.net.hostapd.time.sleep") as sleep:
            self.assertFalse(hostapd.wait_enabled("wlo1_ap", alive=lambda: False))
        sleep.assert_not_called()

    def test_daemons_running(self) -> None:
        st = mock.Mock(supervisor="fake")
        self.assertTrue(strategies.HostapdStrategy().daemons_running(st))

    def test_each_strategy_says_which_programs_keep_it_up(self) -> None:
        st = HotspotState(
            method="",
            base_interface="wlo1",
            ap_interface="wlo1_ap",
            ssid="s",
            channel=1,
            band="2.4",
            same_channel_required=False,
        )
        self.sup.alive = lambda: False
        self.assertFalse(strategies.HostapdStrategy().daemons_running(st))
        self.assertFalse(strategies.P2pStrategy().daemons_running(st))
        self.assertTrue(strategies.NmVirtualStrategy().daemons_running(st))  # NetworkManager's own
        self.assertTrue(strategies.NmSingleStrategy().daemons_running(st))


class KilledStartCleanUpTests(unittest.TestCase):
    """hostapd_ap.clean_up: what a hostapd start killed before it saved its state left."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.sup = FakeSup()
        mock.patch("twinfi_cli.net.supervisor.get", return_value=self.sup).start()
        self.pidfile_stops: List[str] = []
        mock.patch(
            "twinfi_cli.net.supervisor.PidfileSupervisor.stop",
            lambda _self, d: self.pidfile_stops.append(d.name),
        ).start()
        self.addCleanup(mock.patch.stopall)
        self.sh = ap_mode_shell(self)
        paths.ensure_run_dir()
        (paths.SYSFS_NET / "wlo1_ap").mkdir(parents=True)

    def deleted(self) -> bool:
        return ["iw", "dev", "wlo1_ap", "del"] in self.sh.calls

    def test_the_interface_hostapd_conf_names(self) -> None:
        paths.HOSTAPD_CONF.write_text("interface=wlo1_ap\nssid=Cafe\n")
        hostapd_ap.clean_up()
        self.assertTrue(self.deleted())
        self.assertFalse(paths.HOSTAPD_CONF.exists())

    def test_killed_before_hostapd_conf_the_one_kept_from_networkmanager(self) -> None:
        # keep_away writes NetworkManager's conf before the interface is created.
        nm.unmanaged_conf_path().parent.mkdir(parents=True, exist_ok=True)
        nm.unmanaged_conf_path().write_text(nm.render_unmanaged_conf("wlo1_ap"))
        hostapd_ap.clean_up()
        self.assertTrue(self.deleted())
        self.assertFalse(nm.unmanaged_conf_path().exists())
        reload = self.sh.calls.index(["nmcli", "general", "reload", "conf"])
        self.assertLess(self.sh.calls.index(["iw", "dev", "wlo1_ap", "del"]), reload, "NM adopts it first")

    def test_nothing_named_nothing_deleted(self) -> None:
        hostapd_ap.clean_up()
        self.assertFalse(self.deleted())

    def test_a_damaged_hostapd_conf_does_not_stop_it(self) -> None:
        paths.HOSTAPD_CONF.write_bytes(b"interface=wlo1_ap\n\xff\xfe")
        hostapd_ap.clean_up()  # no UnicodeDecodeError
        self.assertTrue(self.deleted())
        self.assertFalse(paths.HOSTAPD_CONF.exists())

    def test_stops_hostapd_by_its_pidfile_too(self) -> None:
        # The killed start may have used pidfiles where this one finds systemd.
        hostapd_ap.clean_up()
        self.assertEqual(self.sup.stopped, ["hostapd"])
        self.assertEqual(self.pidfile_stops, ["hostapd"])

    def test_dnsmasq_by_both_too(self) -> None:
        paths.DNSMASQ_CONF.write_text("interface=wlo1_ap\n")
        sharing.clean_up()
        self.assertEqual(self.sup.stopped, ["dnsmasq"])
        self.assertEqual(self.pidfile_stops, ["dnsmasq"])
        self.assertFalse(paths.DNSMASQ_CONF.exists())


class NmStrategyTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_virtual_start_and_stop(self) -> None:
        sh = ap_mode_shell(self)
        with Transaction() as tx:
            state = strategies.NmVirtualStrategy().start(ctx(), tx)
            tx.commit()
        keyfile = paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection"
        self.assertIn("interface-name=wlo1_ap", keyfile.read_text())
        self.assertIn("cloned-mac-address=02:", keyfile.read_text())
        self.assertEqual(oct(keyfile.stat().st_mode & 0o777), "0o600")
        self.assertFalse(any("secret123" in " ".join(c) for c in sh.calls))  # never on a command line
        self.assertEqual(state.connection_id, "twinfi-hotspot")
        self.assertEqual(state.sta_ssid_at_start, "Home")

        strategies.NmVirtualStrategy().stop(state)
        self.assertTrue(sh.called("nmcli", "connection", "delete", "id", "twinfi-hotspot"))
        self.assertFalse(keyfile.exists())
        self.assertFalse((paths.SYSFS_NET / "wlo1_ap").exists())

    def test_ipv6_needs_hostapd_mode(self) -> None:
        ap_mode_shell(self)
        c = ctx()
        c.ipv6 = True
        with Transaction() as tx:
            state = strategies.NmVirtualStrategy().start(c, tx)
            tx.commit()
        self.assertIn("IPv6 for devices needs hostapd mode", " ".join(state.notes))
        self.assertEqual(state.ipv6, {})

    def test_tries_anyway_when_networkmanager_is_slow_to_adopt_the_interface(self) -> None:
        sh = ap_mode_shell(self)
        with (
            mock.patch("twinfi_cli.net.nm.wait_until_available", return_value=False),
            self.assertLogs("twinfi_cli.net.strategies.nm_hotspot", "WARNING") as logs,
            Transaction() as tx,
        ):
            state = strategies.NmVirtualStrategy().start(ctx(), tx)
            tx.commit()
        self.assertIn("hasn't adopted wlo1_ap yet", logs.output[0])
        # Activation often works a moment later; failing here would give up a hotspot that would start.
        self.assertTrue(sh.matching("nmcli", "--wait"))
        self.assertEqual(state.ap_interface, "wlo1_ap")

    def test_activation_failure_rolls_back(self) -> None:
        sh = ap_mode_shell(self)
        sh.on("nmcli", "--wait", rc=4, stderr="Error: Connection activation failed")
        with self.assertRaises(SetupError):
            with Transaction() as tx:
                strategies.NmVirtualStrategy().start(ctx(), tx)
        self.assertTrue(sh.called("nmcli", "connection", "delete", "id", "twinfi-hotspot"))
        self.assertFalse((paths.SYSFS_NET / "wlo1_ap").exists())

    def start_wide(self, sh: FakeShell) -> Tuple[HotspotState, str]:
        with Transaction() as tx:
            c = wide_ctx()
            c.sta_channel = c.channel
            state = strategies.NmVirtualStrategy().start(c, tx)
            tx.commit()
        return state, (paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection").read_text()

    def test_asks_for_80mhz(self) -> None:
        _, keyfile = self.start_wide(ap_mode_shell(self))
        self.assertIn("channel-width=80", keyfile)

    def test_steps_down_when_networkmanager_leaves_the_wifis_channel(self) -> None:
        sh = ap_mode_shell(self)

        def info(argv: List[str]) -> shell.Result:
            wide = "channel-width" in (paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection").read_text()
            channel = "channel 153 (5765 MHz), width: 80 MHz" if wide else "channel 149 (5745 MHz), width: 20 MHz"
            return shell.Result(argv, 0, f"Interface x\n\tssid Cafe\n\ttype AP\n\t{channel}\n", "")

        sh.on("iw", "dev", "wlo1_ap", "info", fn=info)
        state, keyfile = self.start_wide(sh)
        self.assertNotIn("channel-width", keyfile)
        self.assertEqual((state.channel, state.width), (149, 20))

    def test_steps_down_to_20mhz_when_activation_fails(self) -> None:
        sh = ap_mode_shell(self)

        def up(argv: List[str]) -> shell.Result:
            wide = "channel-width" in (paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection").read_text()
            return shell.Result(argv, 4 if wide else 0, "", "Error: activation failed")

        sh.on("nmcli", "--wait", fn=up)
        _, keyfile = self.start_wide(sh)
        self.assertNotIn("channel-width", keyfile)
        self.assertEqual(len(sh.matching("nmcli", "--wait")), 2)

    def test_single_uses_base_interface(self) -> None:
        sh = ap_mode_shell(self)
        with Transaction() as tx:
            state = strategies.NmSingleStrategy().start(ctx(allow=True), tx)
            tx.commit()
        self.assertEqual(state.ap_interface, "wlo1")
        self.assertFalse(sh.called("iw", "dev", "wlo1", "interface", "add"))
        self.assertIsNone(state.sta_ssid_at_start)  # WiFi is dropped on purpose: nothing for the watcher to follow
        strategies.NmSingleStrategy().stop(state)
        self.assertFalse(sh.called("iw", "dev", "wlo1", "del"))

    def test_not_ap_after_activation(self) -> None:
        ap_mode_shell(self, ap_up=False)
        with mock.patch("twinfi_cli.net.iface.wait_for_broadcast", return_value=False):
            with self.assertRaises(SetupError):
                with Transaction() as tx:
                    strategies.NmVirtualStrategy().start(ctx(), tx)


@unittest.skipUnless(wpa.jeepney_installed(), "needs the jeepney D-Bus library")
class WifiDirectOverDBusWidthTests(unittest.TestCase):
    def test_tried_once_because_the_bus_has_no_width_option(self) -> None:
        isolate_paths(self)
        FakeShell(["dnsmasq"]).install(self)
        bus = FakeBus().install(self)
        with mock.patch.object(p2p_group, "_wait_for_group", return_value=None), self.assertRaises(SetupError):
            with Transaction() as tx:
                strategies.P2pStrategy().start(wide_ctx(), tx)
        self.assertEqual(bus.members().count("GroupAdd"), 1)


if __name__ == "__main__":
    unittest.main()
