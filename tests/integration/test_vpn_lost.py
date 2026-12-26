"""End-to-end: the settings are damaged or gone while the hotspot's devices are kept to a VPN.

Everything stays as it is, or the way out is closed: nothing is set up anew from the defaults, which have no VPN.
"""

import dataclasses
import io
import json
import os
import shutil
import signal
import time
import unittest.mock as mock
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from itertools import chain, repeat
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from tests.integration.base import PHONE, alive
from tests.integration.test_vpn import VpnTestCase
from tests.integration.test_watcher import GIVE_UP, FakeClock
from twinfi_cli import state as state_store
from twinfi_cli.config import store
from twinfi_cli.config.window import Schedule
from twinfi_cli.core import lock, paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import vpnlink, vpnwall
from twinfi_cli.schema import VpnRecord
from twinfi_cli.services import hotspot, phone, schedule, watch

LAPTOP = "11:22:33:44:55:77"
REFUSED = "sudo twinfi restore FILE"
ANEW = "start with what is left: sudo twinfi start"  # with no hotspot there is nothing to stop
SHUT = "mangle twinfi_vpn_forward -i wlo1_ap -j DROP"  # whatever is up
BY_ITSELF = hotspot.StartOptions(automatic=True)


def kill(pidfile: str) -> None:
    os.kill(int((paths.RUN_DIR / pidfile).read_text()), signal.SIGKILL)


class LostSettingsTests(VpnTestCase):
    running_command = False

    def setUp(self) -> None:
        super().setUp()
        self.update_world(vpns=["wg0"])
        self.twinfi_ok("start")
        self.twinfi_ok("sites", "block", "example.com")
        self.twinfi_ok("sites", "block", "example.org", "--device", PHONE)
        self.twinfi_ok("guest", "on")
        self.twinfi_ok("vpn", "on")
        self.good = self.twinfi_ok("backup", "-")

    def lose(self, how: str = "damaged") -> None:
        if how == "damaged":
            paths.CONFIG_PATH.write_text("{ damaged")
        elif how == "missing":
            paths.CONFIG_PATH.unlink()
        else:
            config = json.loads(paths.CONFIG_PATH.read_text())
            config["profiles"]["other"] = config["profiles"].pop("default")
            paths.CONFIG_PATH.write_text(json.dumps({**config, "active_profile": "other"}))

    def as_set_up(self) -> Tuple[object, ...]:
        """All that sends devices, and their DNS, somewhere."""
        confs = {path.name: path.read_text() for path in paths.RUN_DIR.glob("*.conf")}
        return sorted(self.world["iptables"]), sorted(self.world.get("policy", [])), confs, vpnwall.dns()

    def watch(self, events: Optional[Dict[float, Callable[[], None]]] = None, until: float = 40.0) -> str:
        """Watch the hotspot that runs, as `twinfi run` does, for ``until`` simulated seconds; what it says."""
        self.update_world(calls=[])  # the record of them makes each tool slower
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
        self.assertLess(clock.now, GIVE_UP)
        return log.getvalue()

    def assert_stopped_for_good(self, said: str) -> None:
        self.assertIn("damaged or gone", said)
        self.assertIn(REFUSED, said)
        self.assertIsNone(self.state())
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        self.assertTrue(paths.STOP_REQUEST.exists())
        self.assert_nothing_left()

    def test_everything_stays_as_it_is(self) -> None:
        before = self.as_set_up()
        for how in ("damaged", "missing", "profile"):
            with self.subTest(how):
                self.assertEqual(self.twinfi("restore", "-", stdin=self.good)[0], 0)
                self.lose(how)
                said = self.watch()
                self.assertEqual(self.as_set_up(), before, said)
                self.assertEqual(said.count(REFUSED), 1, said)
                self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("on", "wg0"))
                self.assertIn(REFUSED, str(self.vpn()["problem"]))
                self.assertIn(REFUSED, self.twinfi_ok("vpn"))

    def test_only_the_same_vpn_is_followed(self) -> None:
        self.lose()
        before, dns = self.as_set_up(), paths.VPN_DNSMASQ_CONF.read_text()
        states: List[Tuple[str, Optional[str], str]] = []

        def look() -> None:
            states.append((self.vpn()["state"], self.vpn()["interface"], str(self.vpn()["problem"])))
            self.assertIn(SHUT, self.forward())
            self.assertIn(REFUSED, states[-1][2])
            self.assertEqual(paths.VPN_DNSMASQ_CONF.read_text(), dns)

        said = self.watch(
            {
                10.0: lambda: self.update_world(vpns=[]),
                40.0: look,
                50.0: lambda: self.update_world(vpns=["wg1"]),
                90.0: look,
                100.0: lambda: self.update_world(vpns=["wg0", "wg1"]),
            },
            until=130.0,
        )
        for state, interface, problem in states:
            self.assertEqual((state, interface), ("down", None))
            self.assertIn("The VPN wg0 isn't up", problem)
        self.assertEqual(len(states), 2)
        self.assertIn("have no internet", said)
        self.assertIn("Devices go through the VPN wg0 now", said)
        self.assertEqual(self.as_set_up(), before)

    def test_a_vpn_there_was_none_of_before_is_not_used(self) -> None:
        self.twinfi_ok("stop")
        self.update_world(vpns=[])
        self.twinfi_ok("start")
        self.lose()
        said = self.watch({10.0: lambda: self.update_world(vpns=["wg0"])})
        self.assertIn(SHUT, self.forward())
        self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("down", None), said)
        self.assertIn("No VPN was up", str(self.vpn()["problem"]))

    def test_other_dns_servers_are_not_asked(self) -> None:
        """The dnsmasq would ask the ones from before, which that VPN may not have."""
        before = self.as_set_up()
        self.lose()
        with mock.patch.object(vpnlink, "dns_servers", return_value=["10.9.9.9"]):
            said = self.watch(until=80.0)
            self.assertIn(SHUT, self.forward())
            self.assertEqual(self.vpn()["state"], "down", said)
            self.assertIn("DNS servers", str(self.vpn()["problem"]))
        self.watch()  # the same ones again
        self.assertEqual(self.as_set_up(), before)
        self.assertEqual(self.vpn()["state"], "on")

    def test_a_vpn_that_names_no_dns_servers_any_more(self) -> None:
        with mock.patch.object(vpnlink, "dns_servers", return_value=["10.8.0.1"]):
            self.twinfi_ok("vpn", "off")
            self.twinfi_ok("vpn", "on")
        self.lose()
        self.watch(until=80.0)  # the public ones, as for any VPN that names none
        self.assertIn(SHUT, self.forward())
        self.assertIn("DNS servers", str(self.vpn()["problem"]))

    def test_a_command_that_fails_once(self) -> None:
        before = self.as_set_up()
        self.lose()
        real, failures = vpnwall._route, [SetupError("ip says no")]

        def route(record: VpnRecord) -> None:
            if failures:
                raise failures.pop()
            real(record)

        def look() -> None:
            self.assertEqual(self.vpn()["state"], "down")
            self.assertIn("ip says no", str(self.vpn()["problem"]))
            self.assertIn(SHUT, self.forward())

        with mock.patch.object(vpnwall, "_route", route):
            self.watch({10.0: lambda: self.update_world(policy=[]), 18.0: look}, until=60.0)
        self.assertEqual(failures, [])
        self.assertEqual(self.as_set_up(), before)
        self.assertEqual(self.vpn()["state"], "on")

    def test_removed_rules_are_loaded_from_the_record(self) -> None:
        before = self.as_set_up()
        self.lose()
        left = [rule for rule in self.world["iptables"] if "twinfi_vpn" not in rule]
        self.watch({10.0: lambda: self.update_world(iptables=left)})
        self.assertEqual(self.as_set_up(), before)

    def test_what_would_have_to_be_rebuilt_closes_the_wall(self) -> None:
        def without_dns_rules() -> None:
            self.update_world(iptables=[rule for rule in self.world["iptables"] if "REDIRECT" not in rule])

        def without_guests() -> None:
            ifaces = self.world["ifaces"]
            del ifaces["wlo1_gu"]["ssid"]
            self.update_world(ifaces=ifaces)

        breaks: Dict[str, Callable[[], None]] = {
            "the VPN's dnsmasq": lambda: kill("dnsmasq-vpn.pid"),
            "a device's dnsmasq": lambda: kill("dnsmasq-sites0.pid"),
            "the DNS rules": without_dns_rules,
            "the guests' network": without_guests,
        }
        for what, broken in breaks.items():
            with self.subTest(what):
                self.twinfi_ok("stop")
                self.twinfi_ok("restore", "-", stdin=self.good)
                self.twinfi_ok("start")
                self.lose()
                said = self.watch({10.0: broken})
                self.assertIsNotNone(self.state(), said)
                self.assertFalse(paths.STOP_REQUEST.exists())
                self.assertIn(SHUT, self.forward())
                self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("down", None))
                self.assertRegex(str(self.vpn()["problem"]), "dnsmasq|DNS")
                self.assertIn(REFUSED, str(self.vpn()["problem"]))

    def test_with_chosen_devices_what_the_others_lose_stops_it(self) -> None:
        """The wall is around the chosen ones alone: the others would reach blocked sites, or the network."""
        self.twinfi_ok("vpn", "on", "--only", LAPTOP)
        self.good = self.twinfi_ok("backup", "-")
        self.lose()
        said = self.watch({10.0: lambda: kill("dnsmasq-vpn.pid")})  # only the chosen ones': shut in
        self.assertEqual((self.vpn()["state"], paths.STOP_REQUEST.exists()), ("down", False), said)
        self.twinfi_ok("restore", "-", stdin=self.good)
        self.lose()
        self.assert_stopped_for_good(self.watch({10.0: lambda: kill("dnsmasq-sites0.pid")}))

    def test_a_dnsmasq_that_asks_other_servers_is_not_used(self) -> None:
        """The VPN's servers changed, its dnsmasq couldn't be started for them, and then the settings were lost."""
        with mock.patch.object(vpnlink, "dns_servers", return_value=["10.8.0.1"]):
            with mock.patch.object(vpnwall, "_answer", side_effect=SetupError("no dnsmasq")):
                self.twinfi("vpn", "on", "--only", LAPTOP)
            self.lose()
            said = self.watch()
            self.assertEqual((self.vpn()["state"], self.vpn()["interface"]), ("down", None), said)
            self.assertIn("DNS servers", str(self.vpn()["problem"]))

    def test_the_status_says_at_once_that_dns_stopped(self) -> None:
        for lost in (False, True):
            with self.subTest(lost=lost):
                if lost:
                    self.lose()
                kill("dnsmasq-vpn.pid")
                deadline = time.monotonic() + 5
                while self.vpn()["state"] == "on" and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(self.vpn()["state"], "down")
                self.assertIn("DNS", str(self.vpn()["problem"]))
                if not lost:
                    self.watch()
                    self.assertEqual(self.vpn()["state"], "on")

    def test_a_dead_hotspot_stops_for_good(self) -> None:
        self.lose()
        self.assert_stopped_for_good(self.watch({10.0: lambda: kill("hostapd.pid")}))

    def test_rules_that_cannot_be_loaded_stop_it(self) -> None:
        self.lose()
        refuse = mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no"))
        with refuse:
            said = self.watch({10.0: lambda: self.update_world(iptables=[])})
        self.assertIn("the firewall says no", said)
        self.assert_stopped_for_good(said)

    def test_the_wifi_moving_stops_it(self) -> None:
        self.lose()
        with mock.patch.object(watch, "decide", return_value="WiFi moved to channel 11"):
            said = self.watch()
        self.assertIn("WiFi moved to channel 11", said)
        self.assert_stopped_for_good(said)

    def test_a_restart_that_finds_no_settings(self) -> None:
        """They went between the look and the start."""
        real = hotspot.stop

        def stop(started_at: Optional[str] = None) -> Optional[state_store.HotspotState]:
            stopped = real(started_at)
            self.lose("missing")
            return stopped

        with mock.patch.object(hotspot, "stop", stop), mock.patch.object(watch, "decide", return_value="a reason"):
            said = self.watch()
        self.assert_stopped_for_good(said)

    def test_commands_change_nothing(self) -> None:
        def saved() -> Dict[str, str]:
            return {path.name: path.read_text() for path in paths.CONFIG_DIR.iterdir() if "corrupt" not in path.name}

        self.twinfi_ok("people", "add", "Ana")
        self.good = self.twinfi_ok("backup", "-")
        for how in ("damaged", "missing", "profile"):
            self.assertEqual(self.twinfi("restore", "-", stdin=self.good)[0], 0)
            self.lose(how)
            before, state = self.as_set_up(), paths.STATE_PATH.read_text()
            files = {name: text for name, text in saved().items() if name != "config.json" or how == "profile"}
            for command in (
                ["vpn", "on"],
                ["vpn", "off"],
                ["vpn", "add", LAPTOP],
                ["vpn", "remove", PHONE],
                ["config", "--set", "vpn=off"],
                ["config", "--set", "ssid=other"],
                ["restart"],
                ["sites", "block", "example.net"],
                ["guest", "off"],
                ["people", "add", "Ben"],
                ["people", "remove", "Ana"],
                ["clients", "pause", PHONE],
                ["clients", "resume", PHONE],
                ["clients", "downtime", PHONE, "00:00-23:59"],
                ["groups", "add", "Kids", PHONE],
                ["profile", "create", "third"],
            ):
                with self.subTest(how, command=command):
                    code, _, err = self.twinfi(*command)
                    self.assertEqual((code, err.count(REFUSED)), (1, 1), err)
                    self.assertIn("sudo twinfi stop", err)
                    self.assertEqual(self.as_set_up(), before)
                    self.assertEqual(paths.STATE_PATH.read_text(), state)
                    left = {name: text for name, text in saved().items() if name in files or name != "config.json"}
                    self.assertEqual(left, files)
            for reads in (["status"], ["vpn"], ["clients"], ["people"], ["config"], ["profile", "list"]):
                with self.subTest(how, command=reads):
                    self.twinfi_ok(*reads)

    def test_settings_lost_while_a_command_waits_for_its_turn(self) -> None:
        real = lock.command_lock

        @contextmanager
        def lost_first(action: str, wait_seconds: float = 10.0) -> Iterator[None]:
            if self.running_command and not store.lost():
                self.lose("missing")
            with real(action, wait_seconds):
                yield

        self.twinfi_ok("people", "add", "Ana")
        self.good = self.twinfi_ok("backup", "-")
        for command in (
            ["vpn", "off"],
            ["vpn", "add", LAPTOP],
            ["vpn", "remove", PHONE],
            ["config", "--set", "vpn=off"],
            ["sites", "block", "example.net"],
            ["sites", "ads", "off"],
            ["guest", "off"],
            ["people", "remove", "Ana"],
            ["clients", "pause", PHONE],
            ["clients", "resume", PHONE],
            ["clients", "limit", PHONE, "500"],
            ["clients", "address", PHONE, "50"],
            ["clients", "forward", PHONE, "8080"],
            ["clients", "unforward", "8080"],
            ["groups", "add", "Kids", PHONE],
            ["profile", "create", "third"],
        ):
            with self.subTest(command=command):
                self.twinfi_ok("restore", "-", stdin=self.good)
                before, state = self.as_set_up(), paths.STATE_PATH.read_text()
                people = paths.PEOPLE_PATH.read_text()
                self.running_command = True
                with mock.patch.object(lock, "command_lock", lost_first):
                    code, _, err = self.twinfi(*command)
                self.running_command = False
                self.assertEqual((code, err.count(REFUSED)), (1, 1), err)
                self.assertEqual((self.as_set_up(), paths.STATE_PATH.read_text()), (before, state))
                self.assertEqual((paths.CONFIG_PATH.exists(), paths.PEOPLE_PATH.read_text()), (False, people))

    def test_settings_lost_during_a_restart(self) -> None:
        real = hotspot.stop

        def stop(started_at: Optional[str] = None) -> Optional[state_store.HotspotState]:
            stopped = real(started_at)
            self.lose("missing")
            return stopped

        with mock.patch.object(hotspot, "stop", stop):
            code, _, err = self.twinfi("restart")
        self.assertEqual((code, err.count(REFUSED), self.state()), (1, 1, None), err)
        self.assertIn(ANEW, err)
        self.assertFalse(paths.CONFIG_PATH.exists())

    def test_the_first_run_guide_starts_anew(self) -> None:
        """What the app runs, once the settings are lost and nothing runs."""
        guide = ("start", "--ssid=Mine", "--password-stdin")
        self.twinfi_ok("profile", "create", "work")
        self.good = self.twinfi_ok("backup", "-")

        ends: Dict[str, Callable[[], object]] = {
            "stopped": lambda: self.twinfi_ok("stop"),
            "rebooted": self.reboot,
            "died": lambda: kill("hostapd.pid"),
        }
        for end, happens in ends.items():
            for how in ("missing", "damaged"):
                with self.subTest(end, how=how):
                    self.twinfi("stop")
                    self.twinfi_ok("restore", "-", stdin=self.good)
                    for path in paths.CONFIG_DIR.glob("*.lost-*"):
                        path.unlink()
                    self.twinfi_ok("start")
                    self.lose(how)
                    code, _, err = self.twinfi(*guide, stdin="another-password\n")  # it runs: frozen
                    self.assertEqual((code, err.count(REFUSED)), (1, 1), err)
                    self.assertIn("sudo twinfi stop", err)
                    happens()
                    code, _, err = self.twinfi("config", "--set", "ssid=Mine")
                    self.assertEqual((code, err.count(REFUSED)), (1, 1), err)
                    self.assertIn("sudo twinfi stop" if end == "died" else ANEW, err)
                    code, _, err = self.twinfi(*guide, stdin="short\n")
                    self.assertNotEqual(code, 0)
                    self.assertTrue(paths.HAD_WALL.exists() and store.lost(), "gave up the settings for a typo")
                    self.twinfi_ok(*guide, stdin="another-password\n")
                    self.assertEqual((self.running().ssid, store.load()["password"]), ("Mine", "another-password"))
                    self.assertIsNone(self.status_json()["vpn"])
                    self.assertFalse(paths.HAD_WALL.exists())
                    (kept,) = paths.CONFIG_DIR.glob("secrets.json.lost-*")
                    self.assertIn("work", kept.read_text())
                    self.twinfi_ok("config", "--set", "ssid=Later")

    def test_restored(self) -> None:
        self.lose()
        self.watch()
        self.twinfi_ok("restore", "-", stdin=self.good)
        self.assertEqual((self.vpn()["state"], self.vpn()["problem"]), ("on", None))
        self.assertNotIn("damaged", self.watch())
        self.twinfi_ok("vpn", "off")
        self.assertEqual(self.ours(), [])

    def test_a_restore_that_races_the_stop_wins(self) -> None:
        """The watcher made up its mind to stop, and the settings came back before it could."""
        real = lock.command_lock

        @contextmanager
        def restored_first(action: str, wait_seconds: float = 10.0) -> Iterator[None]:
            if action == "stop" and store.lost():
                patched.stop()
                self.twinfi_ok("restore", "-", stdin=self.good)
            with real(action, wait_seconds):
                yield

        def cannot() -> None:
            self.update_world(iptables=[])
            broken.start()

        for reason in ("the wall", "a restart"):
            with self.subTest(reason):
                self.lose()
                patched = mock.patch.object(lock, "command_lock", restored_first)
                broken = mock.patch.object(vpnwall, "_filter", side_effect=SetupError("the firewall says no"))
                patched.start()
                if reason == "the wall":
                    said = self.watch({10.0: cannot, 12.0: broken.stop}, until=60.0)
                else:
                    whys = chain(["WiFi moved to channel 11"], repeat(None))
                    with mock.patch.object(watch, "decide", side_effect=whys):
                        said = self.watch()
                self.assertFalse(store.lost(), said)
                self.assertIsNotNone(self.state(), said)
                self.assertFalse(paths.STOP_REQUEST.exists())
                self.assertEqual((self.vpn()["state"], self.vpn()["problem"]), ("on", None), said)

    def test_another_hotspot_is_not_stopped(self) -> None:
        self.lose()
        st = self.running()
        self.assertFalse(hotspot.stop_if(dataclasses.replace(st, started_at="earlier"), hotspot.settings_lost))
        self.assertFalse(paths.STOP_REQUEST.exists())
        self.assertTrue(hotspot.stop_if(st, hotspot.settings_lost))
        self.assertTrue(paths.STOP_REQUEST.exists())
        self.assertFalse(hotspot.stop_if(st, hotspot.settings_lost))

    def test_stopped_and_started_again(self) -> None:
        for how in ("damaged", "missing"):
            with self.subTest(how):
                self.twinfi_ok("restore", "-", stdin=self.good)
                if self.state() is None:
                    self.twinfi_ok("start")
                self.lose(how)
                self.watch()
                self.twinfi_ok("stop")
                self.assert_nothing_left()
                self.twinfi_ok("start")  # someone asked for it: with the defaults
                self.assertIsNone(self.status_json()["vpn"])
                self.assertFalse(store.config_damaged())
                self.twinfi_ok("stop")
                paths.STOP_REQUEST.unlink()
                hotspot.start(BY_ITSELF)

    def test_no_automatic_start(self) -> None:
        self.twinfi_ok("stop", "--for-resume")
        marker = paths.RESUME_MARKER.read_text()
        for how in ("damaged", "missing"):
            self.lose(how)
            for command in (["start", "--resume"], ["schedule", "apply"], ["run"]):
                always = Schedule("00:00", "23:59", "daily")
                with self.subTest(how, command=command), mock.patch.object(schedule, "current", return_value=always):
                    paths.RESUME_MARKER.write_text(marker)
                    paths.STOP_REQUEST.unlink()
                    _, _, err = self.twinfi(*command)
                    self.assertIn(REFUSED, err)
                    self.assertIsNone(self.state())
                    self.assertTrue(paths.STOP_REQUEST.exists())
            self.twinfi_ok("restore", "-", stdin=self.good)

    def test_phones_can_still_be_kept_out(self) -> None:
        phone.save(on=True, devices=["aa:bb:cc:dd:ee:01"])
        self.lose()
        self.twinfi_ok("phone", "off")
        self.assertFalse(json.loads(self.twinfi_ok("phone", "--json"))["on"])

    def test_status_says_why_nothing_starts(self) -> None:
        why = "doesn't start by itself"
        self.twinfi_ok("stop")
        self.assertFalse(self.status_json()["settings_lost"])
        self.assertNotIn(why, self.twinfi_ok("status"))
        for how in ("damaged", "missing"):
            self.lose(how)
            for look in ("first", "second"):  # the first look moves a damaged file aside
                with self.subTest(how, look=look):
                    _, out, err = self.twinfi("status")
                    self.assertIn(why, out + err)
                    self.assertIn("sudo twinfi restore FILE", out + err)
                    self.assertTrue(self.status_json()["settings_lost"])
            self.twinfi_ok("restore", "-", stdin=self.good)
            self.assertFalse(self.status_json()["settings_lost"])

    def test_status_says_so_without_a_vpn_too(self) -> None:
        self.twinfi_ok("vpn", "off")
        self.lose()
        _, out, err = self.twinfi("status")  # it runs on, but won't come back at the next boot
        self.assertIn("doesn't start by itself", out + err)
        self.assertNotIn("sudo twinfi start", out + err)
        self.twinfi_ok("stop")
        _, out, err = self.twinfi("status")
        self.assertIn("sudo twinfi start", out + err)
        self.twinfi_ok("start")  # someone's: the defaults are chosen now
        self.assertFalse(self.status_json()["settings_lost"])

    def test_a_fresh_install_starts_by_itself(self) -> None:
        self.twinfi_ok("vpn", "off")
        self.twinfi_ok("stop")
        self.lose("missing")
        self.assertFalse(self.status_json()["settings_lost"])
        paths.STOP_REQUEST.unlink()
        hotspot.start(BY_ITSELF)

    def reboot(self) -> None:
        """Without a stop: the programs and the firewall are gone, and so is the run directory."""
        for pidfile in paths.RUN_DIR.glob("*.pid"):
            kill(pidfile.name)
        shutil.rmtree(paths.RUN_DIR)
        ifaces = {name: each for name, each in self.world["ifaces"].items() if name not in ("wlo1_ap", "wlo1_gu")}
        self.update_world(iptables=[], ip6tables=[], policy=[], ifaces=ifaces)

    def test_the_wall_is_known_after_a_reboot(self) -> None:
        for how in ("missing", "damaged"):
            with self.subTest(how):
                self.twinfi_ok("restore", "-", stdin=self.good)
                self.twinfi("start")
                self.reboot()
                self.lose(how)
                code, _, err = self.twinfi("config", "--set", "ssid=other")  # the defaults would look chosen then
                self.assertEqual((code, err.count(REFUSED)), (1, 1), err)
                with self.assertRaises(hotspot.StartRefused):
                    hotspot.start(BY_ITSELF)
                self.assertIsNone(self.state())
        self.twinfi_ok("start")  # someone's, with the defaults
        self.assertIsNone(self.status_json()["vpn"])
        self.twinfi_ok("config", "--set", "ssid=other")
        self.reboot()
        hotspot.start(BY_ITSELF)

    def test_the_mark_goes_with_the_vpn(self) -> None:
        self.assertTrue(paths.HAD_WALL.exists())
        self.twinfi_ok("vpn", "off")
        self.assertFalse(paths.HAD_WALL.exists())
        self.twinfi_ok("vpn", "on")
        self.assertTrue(paths.HAD_WALL.exists())
        self.twinfi_ok("stop")
        self.assertTrue(paths.HAD_WALL.exists())
        self.twinfi_ok("config", "--set", "vpn=off")  # with no hotspot
        self.assertFalse(paths.HAD_WALL.exists())
        self.twinfi_ok("restore", "-", stdin=self.good)
        self.assertFalse(paths.HAD_WALL.exists())
        self.twinfi_ok("start")
        self.assertTrue(paths.HAD_WALL.exists())
        self.assertNotIn(paths.HAD_WALL.name, self.twinfi_ok("backup", "-"))
        self.twinfi_ok("profile", "create", "plain")
        self.twinfi_ok("stop")
        self.twinfi_ok("profile", "use", "plain")
        self.twinfi_ok("config", "--set", "vpn=off")
        paths.HAD_WALL.touch()
        self.twinfi_ok("start")
        self.assertFalse(paths.HAD_WALL.exists())

    def test_the_wall_is_known_after_a_crash(self) -> None:
        """The hotspot died, and what restarts it is another watcher."""
        self.lose("missing")
        kill("hostapd.pid")
        with self.assertRaises(hotspot.StartRefused):
            hotspot.start(BY_ITSELF)
        self.assertIsNone(self.state())
        self.assert_nothing_left()

    def test_a_watcher_adopts_the_frozen_hotspot(self) -> None:
        self.lose()
        self.assertIn("Adopting", self.watch(until=20.0))
        self.assertTrue(alive(paths.VPN_DNSMASQ_PID))
