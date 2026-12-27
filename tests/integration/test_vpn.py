"""End-to-end: devices through a VPN of this computer, against the simulated network stack."""

import io
import json
import unittest.mock as mock
from contextlib import redirect_stderr, redirect_stdout
from typing import Callable, Dict, List, Optional

from tests.integration.base import PHONE, FakeWorldTestCase, alive
from tests.integration.test_watcher import GIVE_UP, FakeClock
from tests.integration.test_wifi_direct import WifiDirectWorld
from tests.support import schema_errors
from twinfi_cli.config import store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import firewall, iface, nm, sitefilter, vpnwall
from twinfi_cli.net.strategies import p2p_group
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.schema import VpnJson, VpnRecord, VpnStatus, conforms
from twinfi_cli.services import hotspot, watch

LAPTOP = "11:22:33:44:55:77"


def watch_for(test: FakeWorldTestCase, until: float, events: Optional[Dict[float, Callable[[], None]]] = None) -> str:
    """Watch the hotspot that runs, as `twinfi run` does, for ``until`` simulated seconds; what it says."""
    test.update_world(calls=[])  # the record of them makes each tool slower
    clock, log = FakeClock({**(events or {}), until: lambda: clock.set()}), io.StringIO()
    watcher = watch.Watcher(hotspot.StartOptions())
    watcher.stop_event = clock
    with (
        mock.patch.object(watch, "time", clock),
        mock.patch.object(watcher, "_finish"),
        redirect_stdout(log),
        redirect_stderr(log),
    ):
        watcher.run()
    test.assertLess(clock.now, GIVE_UP)
    return log.getvalue()


class VpnTestCase(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def twinfi_ok(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return out + err

    def vpn(self) -> VpnJson:
        vpn = self.status_json()["vpn"]
        assert vpn is not None, "status shows no VPN"
        return vpn

    def ours(self) -> List[str]:
        """The rules in the firewall that keep devices to the VPN."""
        return [rule for rule in self.world["iptables"] if "twinfi_vpn" in rule]

    def forward(self) -> List[str]:
        return [rule for rule in self.ours() if rule.startswith("mangle twinfi_vpn_forward ")]

    def calls(self) -> List[str]:
        return [" ".join(call) for call in self.world["calls"]]

    def assert_nothing_left(self) -> None:
        self.assertEqual(self.ours(), [])
        self.assertEqual([rule for rule in self.world.get("ip6tables", []) if "vpn" in rule], [])
        self.assertEqual(self.world.get("policy", []), [])
        self.assertFalse(alive(paths.VPN_DNSMASQ_PID))
        self.assertEqual([path.name for path in paths.RUN_DIR.iterdir() if "vpn" in path.name], [])


class VpnTests(VpnTestCase):
    def test_the_wall_stands_before_devices_can_join(self) -> None:
        self.assertIn("applies when the hotspot runs", self.twinfi_ok("vpn", "on"))
        self.twinfi_ok("start")
        calls = self.calls()
        wall = next(i for i, call in enumerate(calls) if call.startswith("iptables-restore"))
        self.assertLess(wall, next(i for i, call in enumerate(calls) if call.startswith("hostapd ")))
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap -j DROP", self.forward())
        self.assertIn("No VPN is up", str(self.vpn()["problem"]))
        self.assertIsNone(self.vpn()["interface"])
        self.assertTrue(any(note.startswith("VPN: No VPN is up") for note in self.running().notes))
        self.assertIn("VPN down", self.twinfi_ok("status"))
        self.assertIn("unreachable default metric 9999", self.world.get("policy", []))
        self.twinfi_ok("stop")
        self.assert_nothing_left()

    def test_no_hotspot_without_the_wall(self) -> None:
        self.twinfi_ok("vpn", "on")
        with mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no")):
            self.assertNotEqual(self.twinfi("start")[0], 0)
        self.assertIsNone(self.state())
        self.assertNotIn("hostapd", [call[0] for call in self.world["calls"]])
        self.assert_nothing_left()

    def test_turned_on_and_off_while_the_hotspot_runs(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        before = self.world["iptables"]
        self.assertIn("They use wg0 now", self.twinfi_ok("vpn", "on"))
        self.assertEqual((self.vpn()["interface"], self.vpn()["devices"]), ("wg0", None))
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap ! -o wg0 -j DROP", self.forward())
        self.assertIn("default dev wg0 metric 1", self.world.get("policy", []))
        gateway = self.running().gateway
        self.assertIn(f"server=9.9.9.9@{gateway}\n", paths.VPN_DNSMASQ_CONF.read_text())
        self.assertTrue(any("--to-ports 10153" in rule and "wlo1_ap" in rule for rule in self.world["iptables"]))
        self.assertTrue(alive(paths.VPN_DNSMASQ_PID))
        self.assertTrue(hotspot.vpn_is_well(self.running(), look_closer=True))
        self.assertIn("wg0", self.twinfi_ok("status"))

        self.assertIn("own connection", self.twinfi_ok("vpn", "off"))
        self.assertIsNone(self.status_json()["vpn"])
        self.assertEqual(self.world["iptables"], before)
        self.assert_nothing_left()
        self.assertIn("don't go through a VPN", self.twinfi_ok("vpn", "off"))

    def test_chosen_devices(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "add", PHONE)
        self.assertEqual((self.vpn()["setting"], self.vpn()["devices"]), ("auto", [PHONE]))
        self.twinfi_ok("vpn", "add", LAPTOP)
        self.assertEqual(self.vpn()["devices"], sorted([PHONE, LAPTOP]))
        drops = [rule for rule in self.forward() if rule.endswith("-j DROP")]
        self.assertTrue(all("--mac-source" in rule or "--ctdir REPLY" in rule for rule in drops), drops)
        shown = self.twinfi_ok("vpn")
        self.assertIn(PHONE, shown)
        self.assertIn("VPNs of this computer: wg0", shown)
        self.twinfi_ok("vpn", "remove", PHONE)
        self.assertEqual(self.vpn()["devices"], [LAPTOP])
        self.assertIn("doesn't go through", self.twinfi_ok("vpn", "remove", PHONE))
        self.assertIn("the last one", self.twinfi_ok("vpn", "remove", LAPTOP))
        self.assertIsNone(self.status_json()["vpn"])
        self.assert_nothing_left()

        self.twinfi_ok("vpn", "on", "wg0", "--only", PHONE)
        self.twinfi_ok("vpn", "on", "--only", PHONE, LAPTOP)
        self.assertEqual(self.vpn()["setting"], "wg0")
        self.twinfi_ok("vpn", "remove", LAPTOP)
        self.twinfi_ok("vpn", "off")
        self.twinfi_ok("vpn", "on")  # every device, whoever was chosen before it was turned off
        self.assertIsNone(self.vpn()["devices"])
        self.twinfi_ok("vpn", "on", "--only", PHONE)
        self.assertIn(PHONE, self.twinfi_ok("vpn", "on", "wg0"))  # it is on: the choice stays, and is said
        self.assertEqual((self.vpn()["setting"], self.vpn()["devices"]), ("wg0", [PHONE]))
        self.twinfi_ok("vpn", "on", "--all")
        self.assertIsNone(self.vpn()["devices"])
        self.assertIn("already", self.twinfi_ok("vpn", "add", PHONE))
        self.assertEqual(self.twinfi("vpn", "remove", PHONE)[0], 2)
        self.assertEqual(self.twinfi("vpn", "on", "--all", "--only", PHONE)[0], 2)

    def test_only_a_vpn(self) -> None:
        self.update_world(vpns=["wg0"])
        code, _, err = self.twinfi("vpn", "on", "wlo1")
        self.assertEqual(code, 2)
        self.assertIn("wg0", err)
        self.assertIsNone(store.load()["vpn"])
        self.twinfi_ok("vpn", "on", "proton0")  # one that isn't up yet
        document: object = json.loads(self.twinfi_ok("vpn", "--json"))
        self.assertEqual(schema_errors(document, VpnStatus), [])
        assert conforms(document, VpnStatus) and document["vpn"] is not None
        self.assertEqual(document["vpn"]["problem"], "The VPN proton0 isn't up.")
        self.assertEqual(
            document["vpns"],
            [{"name": "wg0", "kind": "wireguard", "up": True, "imported": False, "wanted": False, "connecting": False}],
        )
        self.assertEqual(json.loads(self.twinfi_ok("vpn", "list", "--json")), document)

    def test_settings_change_at_once(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.assertIn("Applied to the running hotspot", self.twinfi_ok("config", "--set", "vpn=wg0"))
        self.assertEqual(self.vpn()["interface"], "wg0")
        self.assertIn("isn't up", self.twinfi_ok("config", "--set", "vpn=tun0"))
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap -j DROP", self.forward())
        self.twinfi_ok("config", "--set", "vpn=off")
        self.assert_nothing_left()

    def test_what_the_hotspot_cannot_do_is_not_saved(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        with mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no")):
            self.assertEqual(self.twinfi("vpn", "on")[0], 1)
        self.assertIsNone(store.load()["vpn"])
        self.assert_nothing_left()

    def test_guests(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("guest", "on")
        self.twinfi_ok("start")
        upstream = f"no-resolv\nserver={self.running().gateway}#10153\n"
        asks = "mangle twinfi_vpn_input -i wlo1_gu -p udp"
        self.assertIn(upstream, paths.GUEST_DNSMASQ_CONF.read_text())
        self.assertFalse(any(rule.startswith(asks) for rule in self.ours()))  # their dnsmasq asks the VPN's
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_gu ! -o wg0 -j DROP", self.forward())
        self.twinfi_ok("vpn", "on", "--only", PHONE)
        self.assertNotIn("no-resolv", paths.GUEST_DNSMASQ_CONF.read_text())
        self.assertTrue(any(r.startswith("mangle twinfi_vpn_forward -i wlo1_gu -m mac") for r in self.forward()))
        self.twinfi_ok("vpn", "on", "--all")
        self.assertIn(upstream, paths.GUEST_DNSMASQ_CONF.read_text())
        self.twinfi_ok("vpn", "off")
        self.assertNotIn("no-resolv", paths.GUEST_DNSMASQ_CONF.read_text())

    def test_blocked_sites_stay_blocked(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("sites", "block", "example.com")
        self.assertIn("local=/example.com/\n", paths.VPN_DNSMASQ_CONF.read_text())
        self.twinfi_ok("sites", "unblock", "all")
        self.assertNotIn("example.com", paths.VPN_DNSMASQ_CONF.read_text())
        self.assertTrue(hotspot.vpn_is_well(self.running()))

    def test_networkmanagers_hotspot(self) -> None:
        self.update_world(vpns=["wg0"], addrs=["10.42.0.1/24"])
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("start", "--method", "nmcli")
        calls = self.calls()
        wall = next(i for i, call in enumerate(calls) if call.startswith("iptables-restore"))
        self.assertLess(wall, next(i for i, call in enumerate(calls) if call.startswith("nmcli --wait")))
        self.assertEqual(self.vpn()["interface"], "wg0")
        self.assertIn("server=9.9.9.9@10.42.0.1\n", paths.VPN_DNSMASQ_CONF.read_text())
        self.assertTrue(hotspot.vpn_is_well(self.running()))
        self.twinfi_ok("stop")
        self.assert_nothing_left()
        self.assertEqual(self.world["iptables"], [])

    def test_networkmanagers_hotspot_without_an_address(self) -> None:
        self.update_world(vpns=["wg0"], addrs=[])
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("start", "--method", "nmcli")
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap -j DROP", self.forward())
        self.assertTrue(any("has no address yet" in note for note in self.running().notes))
        self.assertFalse(hotspot.vpn_is_well(self.running()))  # the watcher tries again

    def test_no_dns_of_their_own(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        with mock.patch("twinfi_cli.net.sitefilter.apply", side_effect=SetupError("No dnsmasq.")):
            shown = self.twinfi_ok("vpn", "on")
        self.assertIn("They use wg0", shown)
        self.assertTrue(any("get no DNS" in note for note in self.running().notes))
        self.assertTrue(any("-p udp -m udp --dport 53 -j DROP" in rule for rule in self.ours()))  # nor another's
        self.assertFalse(hotspot.vpn_is_well(self.running()))

    def test_not_applied_is_never_shown_as_safe(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        config = store.load()
        config["profiles"][config["active_profile"]]["vpn"] = "auto"
        store.save(config)
        self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("not_applied", None))
        for shown in (self.twinfi_ok("vpn"), self.twinfi_ok("status")):
            self.assertIn("isn't applied", shown)
            self.assertNotIn("no internet", shown)
        self.twinfi_ok("vpn", "on")
        self.assertEqual((self.vpn()["state"], self.vpn()["problem"]), ("on", None))
        self.update_world(iptables=[rule for rule in self.world["iptables"] if "vpn" not in rule])
        self.assertEqual(self.vpn()["state"], "not_applied")  # another program emptied the firewall
        self.twinfi_ok("vpn", "on")
        self.update_world(vpns=[])
        self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("down", None))  # though none has followed yet

    def test_restored_settings_apply_to_the_vpn(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        with_vpn = self.twinfi_ok("backup", "-")
        self.twinfi_ok("vpn", "off")
        self.twinfi_ok("start")
        self.twinfi_ok("restore", "-", stdin=with_vpn)
        self.assertEqual(self.vpn()["state"], "on")
        self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap ! -o wg0 -j DROP", self.forward())
        self.assertIn("past the VPN", self.twinfi_ok("restore", "--undo"))
        self.assertIsNone(self.status_json()["vpn"])
        self.assert_nothing_left()
        with mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no")):
            said = self.twinfi_ok("restore", "-", stdin=with_vpn)
        self.assertIn("the firewall says no", said)
        self.assertIn("use this computer's own connection", said)
        self.assertEqual(self.vpn()["state"], "not_applied")

    def test_turned_off_but_blocked_sites_are_not_back(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("sites", "block", "example.com", "--device", PHONE)
        with mock.patch.object(sitefilter, "_set_up", side_effect=SetupError("No dnsmasq.")):
            code, _, err = self.twinfi("vpn", "off")
        self.assertEqual(code, 1)
        self.assertIn("No dnsmasq.", err)
        self.assertIsNone(self.status_json()["vpn"])
        self.assertFalse(hotspot.vpn_is_well(self.running()))
        watch.Watcher(hotspot.StartOptions())._keep_to_vpn(self.running(), watch.Memory())
        self.assertTrue(hotspot.vpn_is_well(self.running()))
        self.assertTrue(any("REDIRECT" in rule and PHONE in rule for rule in self.world["iptables"]))

    def test_the_last_one_removed_but_blocked_sites_are_not_back(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "add", PHONE)
        self.twinfi_ok("sites", "block", "example.com", "--device", PHONE)
        with mock.patch.object(sitefilter, "_set_up", side_effect=SetupError("No dnsmasq.")):
            code, _, err = self.twinfi("vpn", "remove", PHONE)
        self.assertEqual((code, "No dnsmasq." in err), (1, True))

    def killed_start(self, *method: str) -> None:
        """A start killed (kill -9) at the last moment, with the network on the air and nothing saved."""
        with (
            mock.patch.object(Transaction, "rollback"),
            mock.patch("twinfi_cli.state.save", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.twinfi("start", *method)[0], 130)
        self.assertTrue(self.ours())

    def wall_falls(self) -> "mock._patch[mock.Mock]":
        """Fails the test if the wall falls while the network is on the air."""
        clean_up = vpnwall.clean_up

        def looked() -> None:
            on_air = [name for name, i in self.world["ifaces"].items() if i.get("ssid") and i["type"] != "managed"]
            self.assertEqual(on_air if vpnwall.remembered() else [], [], "the wall fell before the network")
            clean_up()

        return mock.patch.object(vpnwall, "clean_up", side_effect=looked)

    def test_a_killed_start_of_networkmanagers_hotspot(self) -> None:
        self.update_world(vpns=["wg0"], addrs=["10.42.0.1/24"])
        self.twinfi_ok("vpn", "on")
        self.killed_start("--method", "nmcli")
        with self.wall_falls() as fell:
            self.twinfi_ok("stop")
        fell.assert_called()
        self.assertEqual(self.world["nm"], {})
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        self.assertFalse(nm.keyfile_path().exists())
        self.assert_nothing_left()

    def test_a_network_that_cannot_be_taken_down_keeps_the_wall(self) -> None:
        self.update_world(vpns=["wg0"], addrs=["10.42.0.1/24"])
        self.twinfi_ok("vpn", "on")
        self.killed_start("--method", "nmcli")
        with (
            mock.patch.object(nm, "down"),
            mock.patch.object(nm, "remove_connection"),
            mock.patch.object(iface, "delete"),
        ):
            for command in ("stop", "start"):
                with self.subTest(command):
                    code, _, err = self.twinfi(command)
                    self.assertEqual(code, 1)
                    self.assertIn("still on the air", err)
                    self.assertIn("mangle twinfi_vpn_forward -i wlo1_ap ! -o wg0 -j DROP", self.forward())
        self.twinfi_ok("stop")
        self.assert_nothing_left()

    def test_a_stop_that_fails_keeps_the_wall(self) -> None:
        self.update_world(vpns=["wg0"], addrs=["10.42.0.1/24"])
        self.twinfi_ok("vpn", "on")
        self.twinfi_ok("start", "--method", "nmcli")
        with (
            mock.patch.object(nm, "down"),
            mock.patch.object(nm, "remove_connection"),
            mock.patch.object(iface, "delete"),
        ):
            self.assertEqual(self.twinfi("stop")[0], 1)
        self.assertTrue(self.ours())
        self.assertIsNotNone(self.state())
        self.twinfi_ok("stop")
        self.assert_nothing_left()

    def test_killed_while_the_devices_change(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "on", "--only", PHONE)
        with mock.patch.object(vpnwall, "_filter", side_effect=KeyboardInterrupt):
            self.assertEqual(self.twinfi("vpn", "on", "--only", LAPTOP)[0], 130)
        self.assertEqual(self.vpn()["state"], "not_applied")  # the laptop goes past it
        watch.Watcher(hotspot.StartOptions())._keep_to_vpn(self.running(), watch.Memory())
        self.assertTrue(any(LAPTOP.upper() in rule for rule in self.forward()))
        self.assertEqual((self.vpn()["state"], self.vpn()["devices"]), ("on", [LAPTOP]))

    def test_settings_that_cannot_be_applied_are_not_kept(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        for before in ([], ["vpn=auto", f"vpn_devices={PHONE}"]):
            with self.subTest(before):
                for setting in before:
                    self.twinfi_ok("config", "--set", setting)
                was = store.load()
                with mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no")):
                    code, _, err = self.twinfi(
                        "config", "--set", "vpn=wg0", "--set", "vpn_devices=", "--set", "width=20"
                    )
                self.assertEqual((code, "the firewall says no" in err), (1, True))
                profile = store.load()["profiles"]["default"]
                self.assertEqual((profile["vpn"], profile["vpn_devices"]), (was["vpn"], was["vpn_devices"]))
                self.assertEqual(profile["width"], "20")
                self.assertTrue(hotspot.vpn_is_well(self.running()))
        self.assertEqual(self.twinfi("config", "--set", "vpn=wlo1")[0], 2)
        self.assertEqual(store.load()["vpn"], "auto")

    def test_another_programs_rules_may_drop_the_dns(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        with mock.patch.object(firewall, "input_dropped", return_value=True):
            said = self.twinfi_ok("vpn", "on")
            self.assertIn("allow UDP/TCP 10153 on wlo1_ap", said)
            self.twinfi_ok("vpn", "on")
            self.assertTrue(hotspot.vpn_is_well(self.running(), look_closer=True))
        self.assertIsNone(self.vpn()["problem"])  # it may work: other rules may let the questions in
        self.assertTrue(str(self.vpn()["hint"]).startswith("If "))
        self.assertEqual(sum("10153" in note for note in self.running().notes), 1)
        # They let them in now: the watcher sees it when it looks closer.
        watch.Watcher(hotspot.StartOptions())._keep_to_vpn(self.running(), watch.Memory())
        self.assertIsNone(self.vpn()["hint"])
        self.assertFalse(any("10153" in note for note in self.running().notes))

    def test_the_hint_follows_the_dns(self) -> None:
        """A device's own sites take a port more."""
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        with mock.patch.object(firewall, "input_dropped", return_value=True):
            self.twinfi_ok("vpn", "on")
            self.twinfi_ok("sites", "block", "example.com", "--device", PHONE)
            self.assertIn("10053, 10153", str(self.vpn()["hint"]))
            self.twinfi_ok("sites", "unblock", "all", "--device", PHONE)
        self.assertNotIn("10053", str(self.vpn()["hint"]))

    def test_the_way_in_fails(self) -> None:
        """What is remembered is what the firewall has: the devices are kept in, and it is said so."""
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        real, calls = vpnwall._filter, 0

        def refuse_the_third(record: VpnRecord) -> None:
            nonlocal calls
            calls += 1
            if calls == 3:  # closed, opened, and now closed again
                raise SetupError("the firewall says no")
            real(record)

        for case, loads, interface, drop in (
            ("closed again", real, None, "-i wlo1_ap -j DROP"),
            ("the firewall takes no rules any more", refuse_the_third, "wg0", "-i wlo1_ap ! -o wg0 -j DROP"),
        ):
            with (
                self.subTest(case),
                mock.patch.object(vpnwall, "_route", side_effect=SetupError("no routes")),
                mock.patch.object(vpnwall, "_filter", side_effect=loads),
            ):
                self.twinfi_ok("vpn", "on")
                self.assertTrue(vpnwall.stands())
                self.assertEqual(vpnwall.through(), interface)
                self.assertIn(f"mangle twinfi_vpn_forward {drop}", self.forward())
                self.assertIn("no routes", str(self.vpn()["problem"]))
                self.assertNotEqual(self.vpn()["state"], "not_applied")
                self.assertFalse(hotspot.vpn_is_well(self.running()))  # tried again
            self.twinfi_ok("vpn", "off")

    def test_shown_without_a_vpn(self) -> None:
        self.assertIn("has no VPN up", self.twinfi_ok("vpn"))
        self.twinfi_ok("start")
        self.assertIn("They have no internet now", self.twinfi_ok("vpn", "on"))
        self.assertIn("Every device goes through the VPN that is up", self.twinfi_ok("vpn"))


class VpnWatcherTests(VpnTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.watcher = watch.Watcher(hotspot.StartOptions())
        self.twinfi_ok("start")

    def look(self, mem: Optional[watch.Memory] = None) -> watch.Memory:
        mem = mem or watch.Memory()
        mem.vpn_mended = float("-inf")
        self.watcher._keep_to_vpn(self.running(), mem)
        return mem

    def test_follows_the_vpn(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        for vpns, through, drop in (
            ([], None, "-i wlo1_ap -j DROP"),
            (["wg1"], "wg1", "-i wlo1_ap ! -o wg1 -j DROP"),
        ):
            with self.subTest(vpns):
                self.update_world(vpns=vpns)
                self.look()
                self.assertEqual(self.vpn()["interface"], through)
                self.assertIn(f"mangle twinfi_vpn_forward {drop}", self.forward())
                self.assertEqual(any(note.startswith("VPN: ") for note in self.running().notes), through is None)

    def test_puts_back_what_others_removed(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        rules, policy = sorted(self.world["iptables"]), sorted(self.world.get("policy", []))
        for what, left in (("policy", []), ("iptables", [rule for rule in rules if "vpn" not in rule])):
            with self.subTest(what):
                self.update_world(**{what: left})
                self.assertFalse(hotspot.vpn_is_well(self.running()))
                self.look()
                self.assertTrue(hotspot.vpn_is_well(self.running()))
                self.assertEqual(
                    (sorted(self.world["iptables"]), sorted(self.world.get("policy", []))), (rules, policy)
                )

    def test_puts_back_the_way_to_the_vpns_dns(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        rules = sorted(self.world["iptables"])
        self.update_world(iptables=[rule for rule in rules if "REDIRECT" not in rule])
        self.assertFalse(hotspot.vpn_is_well(self.running()))
        self.look()
        self.assertEqual(sorted(self.world["iptables"]), rules)
        self.assertTrue(hotspot.vpn_is_well(self.running()))

    def test_other_dns_servers(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        with mock.patch("twinfi_cli.net.vpnlink.dns_servers", return_value=["10.8.0.1"]):
            self.assertTrue(hotspot.vpn_is_well(self.running()))
            self.look()
        self.assertEqual(self.vpn()["dns"], ["10.8.0.1"])

    def test_saved_without_the_command(self) -> None:
        """The profile changed, say from a backup: the hotspot follows."""
        self.update_world(vpns=["wg0"])
        config = store.load()
        config["profiles"][config["active_profile"]]["vpn"] = "auto"
        store.save(config)
        self.assertEqual(self.vpn()["state"], "not_applied")
        self.look()
        self.assertEqual(self.vpn()["interface"], "wg0")

    def test_stops_the_hotspot_if_devices_would_get_past_it(self) -> None:
        self.twinfi_ok("vpn", "on")
        self.update_world(iptables=[])
        with mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no")):
            mem = self.look()
            self.assertIn("the firewall says no", str(mem.past_vpn))
            self.assertTrue(self.watcher._stop_wanted(self.running(), mem))
        self.assertIsNone(self.state())
        self.assertTrue(paths.STOP_REQUEST.exists())
        self.assert_nothing_left()

    def test_looks_at_nothing_without_a_vpn(self) -> None:
        before = len(self.world["calls"])
        self.look()
        self.assertEqual(len(self.world["calls"]), before)


class WifiDirectVpnTests(WifiDirectWorld, VpnTestCase):
    phy = WifiDirectWorld.phy

    def test_the_wall_falls_after_the_group(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        clean_up, groups = vpnwall.clean_up, []

        def looked() -> None:
            groups.append(vpnwall.remembered() is not None and "p2p-wlo1-0" in self.world["ifaces"])
            clean_up()

        with (
            mock.patch.object(vpnwall, "clean_up", side_effect=looked),
            mock.patch.object(p2p_group, "share_connection", side_effect=SetupError("no")),
        ):
            self.assertNotEqual(self.twinfi("start")[0], 0)
        self.assertEqual(set(groups), {False})
        self.assert_nothing_left()

    def test_a_killed_start(self) -> None:
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("vpn", "on")
        with (
            mock.patch.object(Transaction, "rollback"),
            mock.patch("twinfi_cli.state.save", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.twinfi("start")[0], 130)
        self.assertIn("p2p-wlo1-0", self.world["ifaces"])
        self.twinfi_ok("stop")
        self.assertNotIn("p2p-wlo1-0", self.world["ifaces"])
        self.assert_nothing_left()
