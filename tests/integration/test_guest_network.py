"""End-to-end: the guest network next to the hotspot's own, against the simulated network stack."""

import contextlib
import json
import unittest.mock as mock
from typing import List

from tests.integration.base import PHONE, FakeWorldTestCase, alive
from twinfi_cli.config import store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import guestwall, hostapd
from twinfi_cli.schema import GuestJson, PersonJson, conforms
from twinfi_cli.services import hotspot

VISITOR = "11:22:33:44:55:77"
GUEST = "wlo1_gu"


class GuestNetworkTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def twinfi_ok(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return out

    def guest(self) -> GuestJson:
        guest = self.hotspot_json()["guest"]
        assert guest is not None, "no guest network runs"
        return guest

    def turn_on(self, *argv: str, stdin: str = "") -> PersonJson:
        document: object = json.loads(self.twinfi_ok("guest", "on", *argv, "--json", stdin=stdin))
        assert conforms(document, PersonJson), document
        return document

    def on_guest(self, tool: str) -> List[str]:
        return [" ".join(call) for call in self.world["calls"] if call[0] == tool and GUEST in " ".join(call)]

    def assert_refused(self, why: str) -> None:
        code, _, err = self.twinfi("guest", "on")
        self.assertEqual(code, 1)
        self.assertIn(why, err)
        self.assertIsNone(self.hotspot_json()["guest"])
        self.assertNotIn(GUEST, self.world["ifaces"])

    def test_none_without_its_dnsmasq(self) -> None:
        self.twinfi_ok("start")
        with mock.patch("twinfi_cli.net.dnsmasq.start", side_effect=SetupError("dnsmasq didn't start.")):
            self.assert_refused("dnsmasq didn't start")

    def test_a_denied_hostapd_names_selinux(self) -> None:
        self.twinfi_ok("start")
        paths.SELINUX_DIR.mkdir()
        (paths.SELINUX_DIR / "enforce").write_text("1")
        denied = "Could not open configuration file '/run/twinfi/guest-hostapd.conf' for reading."
        with (
            mock.patch("twinfi_cli.net.hostapd.wait_enabled", return_value=False),
            mock.patch("twinfi_cli.net.supervisor.PidfileSupervisor.logs", return_value=denied),
        ):
            self.assert_refused("second network. SELinux")

    def test_turned_on_and_off_while_the_hotspot_runs(self) -> None:
        self.assertIn("There is no guest network", self.twinfi_ok("guest"))
        self.twinfi_ok("start")
        rules, conf, before = self.world["iptables"], paths.HOSTAPD_CONF.read_text(), self.running()

        document = self.turn_on()
        self.assertIsNone(document["problem"])
        join = document["join"]
        self.assertEqual(join["ssid"], f"{before.ssid} Guest")
        self.assertEqual((self.guest()["interface"], self.guest()["ssid"]), (GUEST, join["ssid"]))
        self.assertNotEqual(self.guest()["subnet"], before.subnet)
        guest_conf = paths.GUEST_HOSTAPD_CONF.read_text()
        for line in (f"channel={before.channel}", "ap_isolate=1", f"deny_mac_file={paths.HOSTAPD_DENY}"):
            self.assertIn(f"{line}\n", guest_conf)
        self.assertIn(f"interface={GUEST}\n", paths.GUEST_DNSMASQ_CONF.read_text())
        # Kept from NetworkManager and walled in before it exists.
        calls = [" ".join(call) for call in self.world["calls"]]
        created = calls.index(f"iw dev wlo1 interface add {GUEST} type __ap")
        self.assertIn(GUEST, (paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf").read_text())
        self.assertLess(max(i for i, call in enumerate(calls) if call.startswith("iptables")), created)
        # The hotspot's own network didn't notice.
        self.assertEqual(paths.HOSTAPD_CONF.read_text(), conf)
        self.assertEqual(self.running().started_at, before.started_at)
        self.assertTrue(alive(paths.HOSTAPD_PID) and alive(paths.GUEST_HOSTAPD_PID) and alive(paths.GUEST_DNSMASQ_PID))

        self.assertNotIn(join["password"], paths.CONFIG_PATH.read_text() + json.dumps(self.status_json()))
        self.assertEqual(paths.GUESTS_PATH.stat().st_mode & 0o777, 0o600)
        self.assertIn(join["ssid"], self.twinfi_ok("status"))
        self.assertIn(join["password"], self.twinfi_ok("guest", "show"))

        self.assertIn("is off", self.twinfi_ok("guest", "off"))
        self.assertIsNone(self.hotspot_json()["guest"])
        self.assertEqual(self.world["iptables"], rules)
        self.assertNotIn(GUEST, self.world["ifaces"])
        self.assertFalse(any(path.name.startswith("guest-") for path in paths.RUN_DIR.iterdir()))
        self.assertIn("There is no guest network", self.twinfi_ok("guest", "off"))
        self.assertEqual(self.turn_on()["join"], join)  # the QR code on the fridge still works

        self.twinfi_ok("stop")
        self.assertEqual(self.world["iptables"], [])
        self.assertEqual(list(self.world["ifaces"]), ["wlo1"])
        self.assertFalse(any(path.name.startswith("guest-") for path in paths.RUN_DIR.iterdir()))

    def test_saved_for_the_next_start(self) -> None:
        self.assertIn("Guest network saved", self.twinfi_ok("guest", "on", "Visitors"))
        self.assertIn("when the hotspot runs", self.twinfi_ok("guest"))
        self.twinfi_ok("start")
        self.assertEqual(self.guest()["ssid"], "Visitors")
        self.twinfi_ok("restart")
        self.assertEqual(self.guest()["ssid"], "Visitors")
        self.turn_on("Friends", "--password-stdin", stdin="friends pass\n")
        self.assertIn(b"Friends".hex(), paths.GUEST_HOSTAPD_CONF.read_text())
        self.assertIn("wpa_passphrase=friends pass\n", paths.GUEST_HOSTAPD_CONF.read_text())

    def test_devices_on_it(self) -> None:
        self.twinfi_ok("start")
        self.twinfi_ok("clients", "limit", VISITOR, "500")
        self.twinfi_ok("clients", "pause", VISITOR)
        self.turn_on()
        self.assertEqual(sum("police rate 500kbit" in call for call in self.on_guest("tc")), 2)
        self.assertTrue(any(self.guest()["gateway"] in call for call in self.on_guest("tc")))  # may still ask for one
        self.update_world(stations=[{"mac": PHONE}, {"mac": VISITOR, "guest": True, "tx_bytes": 5, "rx_bytes": 6}])
        paths.GUEST_LEASES.write_text(f"9 {VISITOR} 10.42.42.17 visitor *\n")
        self.assertEqual([(c["mac"], c["guest"]) for c in self.clients_json()], [(PHONE, False), (VISITOR, True)])
        visitor = self.clients_json()[1]
        self.assertEqual((visitor["ip"], visitor["used_bytes"]), ("10.42.42.17", 11))
        self.assertIn("visitor", self.twinfi_ok("guest"))
        self.assertIn("(guest network)", self.twinfi_ok("clients"))

        self.twinfi_ok("clients", "unlimit", VISITOR)
        self.assertIn("filter del dev wlo1_gu egress pref 49152", self.on_guest("tc")[-1])
        self.twinfi_ok("clients", "disconnect", VISITOR, "--block")  # from both, and not only until the next start
        self.assertTrue(any(f"deny_acl ADD_MAC {VISITOR}" in call for call in self.on_guest("hostapd_cli")))
        self.assertIn(VISITOR, paths.HOSTAPD_DENY.read_text())
        self.twinfi_ok("clients", "unblock", VISITOR)
        self.assertIn(f"deny_acl DEL_MAC {VISITOR}", self.on_guest("hostapd_cli")[-1])

    def test_devices_that_change_networks(self) -> None:
        self.twinfi_ok("start")
        self.turn_on()
        self.update_world(stations=[{"mac": VISITOR, "guest": True}])
        paths.DNSMASQ_LEASES.write_text(f"9 {VISITOR} 192.168.42.17 visitor *\n")  # from before
        paths.GUEST_LEASES.write_text(f"9 {VISITOR} 10.42.42.17 visitor *\n")
        with mock.patch.object(hostapd, "stations", return_value=None):  # as without root
            client = self.clients_json()[0]
        self.assertEqual((client["ip"], client["guest"]), ("10.42.42.17", True))
        self.twinfi_ok("clients", "address", VISITOR, "50")  # on the hotspot's own network, for when it is there
        self.assertFalse(any("deauthenticate" in call for call in self.on_guest("hostapd_cli")))

    def test_put_right_when_it_went_down(self) -> None:
        self.twinfi_ok("start")
        self.turn_on()
        self.assertTrue(hotspot.guest_is_well(self.running()))
        ifaces = self.world["ifaces"]
        del ifaces[GUEST]["ssid"]  # hostapd is gone
        self.update_world(ifaces=ifaces)
        self.assertFalse(hotspot.guest_is_well(self.running()))
        with mock.patch.object(hostapd, "deny", side_effect=lambda name, _mac: name != GUEST):
            self.twinfi_ok("clients", "disconnect", PHONE, "--block")  # doesn't depend on it
        hotspot.mend_guest()
        self.assertTrue(hotspot.guest_is_well(self.running()))
        with mock.patch.object(guestwall, "_public_networks", return_value=["130.89.0.0/16"]):  # joined since
            self.assertFalse(hotspot.guest_is_well(self.running()))
            hotspot.mend_guest()
            self.assertTrue(hotspot.guest_is_well(self.running()))
        self.assertTrue(any("-d 130.89.0.0/16 -j DROP" in rule for rule in self.world["iptables"]))
        self.update_world(
            guest_hostapd_fails=True, ifaces={k: v for k, v in self.world["ifaces"].items() if k != GUEST}
        )
        hotspot.mend_guest()
        self.assertIsNone(self.running().guest)  # and `status` says so
        self.assertTrue(any(note.startswith("No guest network: ") for note in self.running().notes))
        hotspot.mend_guest()

    def test_a_limit_holds_on_both_networks_or_on_none(self) -> None:
        self.twinfi_ok("start")
        self.turn_on()
        with mock.patch("twinfi_cli.net.clients._attach_clsact", side_effect=[None, SetupError("no tc")]):
            self.assertNotEqual(self.twinfi("clients", "limit", PHONE, "500")[0], 0)
        tc = self.world["tc"]
        self.assertIn("filter del dev wlo1_ap ingress pref 49152", tc[-4:])

    def test_blocked_sites_and_settings_of_the_hotspot(self) -> None:
        self.twinfi_ok("start")
        self.turn_on()
        pid = paths.GUEST_HOSTAPD_PID.read_text()
        self.assertFalse(any("853" in rule and GUEST in rule for rule in self.world["iptables"]))
        self.twinfi_ok("sites", "block", "example.com")
        self.assertIn("local=/example.com/\n", paths.GUEST_DNSMASQ_CONF.read_text())
        self.assertEqual(sum("853" in rule and GUEST in rule for rule in self.world["iptables"]), 2)
        with mock.patch("twinfi_cli.net.strategies.sharing.block_sites", side_effect=SetupError("no")):
            self.assertEqual(self.twinfi("sites", "block", "example.org")[0], 1)
        self.assertIn("local=/example.org/\n", paths.GUEST_DNSMASQ_CONF.read_text())  # guests don't depend on it
        self.twinfi_ok("sites", "unblock", "all")
        self.assertFalse(any("853" in rule and GUEST in rule for rule in self.world["iptables"]))
        st = self.running()
        self.assertTrue(hotspot.set_metered(st, True))  # as the watcher does
        self.assertIn("ANDROID_METERED", paths.GUEST_DNSMASQ_CONF.read_text())
        self.assertTrue(hotspot.set_metered(st, False))
        self.twinfi_ok("config", "--set", "metered=yes")
        self.assertIn("ANDROID_METERED", paths.GUEST_DNSMASQ_CONF.read_text())
        self.assertEqual(paths.GUEST_HOSTAPD_PID.read_text(), pid)  # guests stayed connected
        self.twinfi_ok("config", "--set", "security=wpa2")
        self.assertNotIn("SAE", paths.GUEST_HOSTAPD_CONF.read_text())

    def test_names_and_passwords_that_would_mix_the_two_up(self) -> None:
        self.twinfi_ok("start")
        own = store.load()
        own_password = own["password"] or ""
        for args, stdin in (
            ([own["ssid"]], ""),
            (["Visitors", "--password-stdin"], own_password + "\n"),
            (["x" * 33], ""),
            (["Visitors", "--password-stdin"], "short\n"),
        ):
            with self.subTest(args):
                self.assertEqual(self.twinfi("guest", "on", *args, stdin=stdin)[0], 2)
        self.assertIsNone(store.load()["guest_ssid"])
        guests = self.turn_on("Visitors")["join"]["password"]
        self.assertEqual(self.twinfi("config", "--set", "ssid=Visitors")[0], 2)
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin=guests + "\n")[0], 2)
        self.assertEqual(self.twinfi("people", "add", "Ana", "--password-stdin", stdin=guests + "\n")[0], 2)
        self.assertEqual(self.twinfi("config", "--set", "guest_ssid=x")[0], 2)  # it has a command of its own

    def test_a_driver_that_cannot_after_all(self) -> None:
        self.update_world(guest_hostapd_fails=True)
        self.twinfi_ok("start")
        rules = self.world["iptables"]
        code, _out, err = self.twinfi("guest", "on")
        self.assertEqual(code, 1)
        self.assertIn("Starting hostapd", err)
        self.assertIsNone(store.load()["guest_ssid"])
        self.assertEqual(self.world["iptables"], rules)
        self.assertNotIn(GUEST, self.world["ifaces"])
        self.twinfi_ok("stop")

        self.twinfi_ok("guest", "on")  # nothing runs to try it on
        self.assertIn("No guest network: ", self.twinfi_ok("start"))
        self.assertTrue(self.status_json()["active"])
        self.assertIn("isn't on the air", self.twinfi("guest")[2])
        self.update_world(guest_hostapd_fails=False)
        self.twinfi_ok("guest", "on")
        self.assertEqual(self.hotspot_json()["notes"], [n for n in self.running().notes if "No guest" not in n])

        with mock.patch.object(hostapd, "wait_enabled", side_effect=[False, True]):  # it runs, and nothing comes of it
            self.assertEqual(self.twinfi("guest", "on", "Other")[0], 1)
        self.assertEqual(store.load()["guest_ssid"], self.guest()["ssid"])  # the one before is back

    def test_without_its_password(self) -> None:
        self.twinfi_ok("guest", "on")
        paths.GUESTS_PATH.unlink()
        self.assertIn("lost", self.twinfi("guest", "show")[2])
        self.assertIn("password is lost", self.twinfi_ok("start"))
        self.assertIsNone(self.turn_on()["problem"])

    def test_a_killed_start_leaves_nothing(self) -> None:
        self.twinfi_ok("guest", "on")
        with mock.patch("twinfi_cli.services.live.offline_now", side_effect=KeyboardInterrupt):
            with contextlib.suppress(KeyboardInterrupt):  # the interrupt may or may not get out of start
                self.twinfi("start")
        self.assertTrue(paths.GUEST_SHARED.exists())
        paths.STATE_PATH.unlink()  # or killed before that
        self.twinfi_ok("stop")
        self.assertEqual((self.world["iptables"], list(self.world["ifaces"])), ([], ["wlo1"]))
        self.assertFalse(alive(paths.GUEST_HOSTAPD_PID) or paths.GUEST_SHARED.exists())

    def test_profiles_have_their_own(self) -> None:
        self.twinfi_ok("guest", "on", "Visitors")
        self.twinfi_ok("profile", "create", "travel")
        self.twinfi_ok("profile", "use", "travel")
        self.assertIsNone(self.status_json()["config"]["guest_ssid"])
        self.assertIn("There is no guest network", self.twinfi("guest", "show")[2])

    def test_a_method_without_one(self) -> None:
        self.twinfi_ok("guest", "on")
        self.update_world(hostapd_fails=True)
        self.assertIn("No guest network: It needs hostapd", self.twinfi_ok("start"))
        self.assertIn("needs hostapd", self.turn_on()["problem"] or "")

    def test_the_wall_that_cannot_be_built(self) -> None:
        self.twinfi_ok("start")
        with mock.patch.object(guestwall, "_build", side_effect=OSError("disk full")):
            code, _out, err = self.twinfi("guest", "on")
        self.assertEqual(code, 1)
        self.assertIn("disk full", err)
        self.assertNotIn(GUEST, self.world["ifaces"])  # nothing without a wall around it
        self.assertIsNone(hotspot.guest_problem() and self.hotspot_json()["guest"])


class OneNetworkCardTests(FakeWorldTestCase):
    def test_a_card_for_one_network(self) -> None:
        for running in (False, True):
            code, _out, err = self.twinfi("guest", "on")
            self.assertEqual(code, 1)
            self.assertIn("can't run a second hotspot network", err)
            self.assertIsNone(store.load()["guest_ssid"])
            if not running:
                self.assertEqual(self.twinfi("start")[0], 0)
        self.assertFalse(self.detect_json()["capability"]["guest_network"])
