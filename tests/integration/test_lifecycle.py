"""End-to-end: the real CLI against the simulated network stack, hostapd and its fallbacks."""

import contextlib
import itertools
import json
import os
import signal
import stat
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from typing import Optional

from tests.integration import fakeworld
from tests.integration.base import PHONE, FakeWorldTestCase, alive, alive_pid
from twinfi_cli import state as state_store
from twinfi_cli.config import store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import adlist, dnsmasq, forwards, hostapd, nm, sitefilter, supervisor
from twinfi_cli.net.strategies import sharing
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.schema import PersonJson, SlowJson, conforms
from twinfi_cli.services import hotspot, live

TABLET = "11:22:33:44:55:66"


class HostapdLifecycleTests(FakeWorldTestCase):
    def test_start_shows_the_password_on_a_terminal_only(self) -> None:
        _, out, _ = self.twinfi("start")  # under systemd, stdout is the journal
        password = store.load()["password"] or "none was set"
        self.assertNotIn(password, out)
        self.assertIn("config --show-password", out)
        self.twinfi("stop")
        with mock.patch("twinfi_cli.core.output.is_interactive", return_value=True):
            _, out, _ = self.twinfi("start")
        self.assertIn(f"Password: {password}", out)

    def test_full_lifecycle(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("is live on", out)
        self.assertIn("Still connected to 'Home'", out)

        st = self.running()
        self.assertEqual((st.method, st.ap_interface, st.channel), ("hostapd", "wlo1_ap", 6))
        self.assertEqual(st.subnet, "192.168.42.0/24")
        world = self.world
        self.assertEqual(world["ifaces"]["wlo1_ap"]["type"], "AP")
        self.assertIn("country_code=IN", world["hostapd_conf"])
        self.assertIn("channel=6", world["hostapd_conf"])
        self.assertEqual(len(world["iptables"]), 7)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
        self.assertTrue(alive(paths.HOSTAPD_PID) and alive(paths.DNSMASQ_PID))
        nm_conf = paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf"
        self.assertIn("unmanaged-devices+=interface-name:wlo1_ap", nm_conf.read_text())
        self.assertLess(
            self.world["calls"].index(["nmcli", "general", "reload", "conf"]),
            self.world["calls"].index(["iw", "dev", "wlo1", "interface", "add", "wlo1_ap", "type", "__ap"]),
        )

        # A random password was generated and stored root-only.
        self.assertEqual(stat.S_IMODE(paths.SECRETS_PATH.stat().st_mode), 0o600)
        self.assertNotIn("changeme", paths.SECRETS_PATH.read_text())
        self.assertFalse(any("password" in " ".join(call) for call in self.world["calls"]))

        self.assertTrue(self.status_json()["active"])
        self.assertEqual(self.hotspot_json()["method"], "hostapd")
        self.assertEqual(self.twinfi("status", "--check")[0], 0)

        code, out, _ = self.twinfi("status")
        self.assertIn("active on wlo1_ap", out)

        code, out, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        world = self.world
        self.assertNotIn("wlo1_ap", world["ifaces"])
        self.assertEqual(world["iptables"], [])
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(alive(paths.HOSTAPD_PID) if paths.HOSTAPD_PID.exists() else False)
        self.assertIsNone(self.state())
        self.assertFalse(nm_conf.exists())
        self.assertEqual(self.twinfi("status", "--check")[0], 3)
        self.assertIn("No hotspot is running", self.twinfi("stop")[1])

    def test_second_start_is_refused(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 3)
        self.assertIn("already running", err)
        self.twinfi("stop")

    def test_clients(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE, "tx_bytes": 5_000_000, "signal": -58}])
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.50 phone *\n")

        listed = self.clients_json()
        self.assertEqual(listed[0]["ip"], "192.168.42.50")
        self.assertEqual((listed[0]["download_bytes"], listed[0]["signal_dbm"]), (5_000_000, -58))
        self.assertIsNone(listed[0]["connected_seconds"])  # not reported: null, not 0
        table = self.twinfi("clients")[1]
        self.assertIn("5.0 MB", table)
        self.assertIn("good", table)

        self.assertEqual(self.twinfi("clients", "limit", "phone", "500")[0], 0)
        self.assertEqual(self.clients_json()[0]["limit_kbps"], 500)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.assertEqual(self.twinfi("clients", "unlimit", "phone")[0], 0)

        code, out, _ = self.twinfi("clients", "disconnect", "192.168.42.50", "--block")
        self.assertEqual(code, 0)
        self.assertEqual(self.world["denied"], [PHONE])
        self.assertEqual(self.running().blocked, [PHONE])
        # hostapd reads the deny file when it restarts (e.g. under systemd), so it holds the block too.
        self.assertIn(f"deny_mac_file={paths.HOSTAPD_DENY}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), f"{PHONE}\n")
        # The block is saved in the profile, so it holds after a stop and start.
        self.assertEqual(self.status_json()["config"]["blocked_macs"], [PHONE])
        self.twinfi("stop")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().blocked, [PHONE])
        self.assertIn(f"deny_mac_file={paths.HOSTAPD_DENY}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), f"{PHONE}\n")

        self.assertEqual(self.twinfi("clients", "unblock", PHONE)[0], 0)
        self.assertEqual(self.running().blocked, [])
        self.assertEqual(paths.HOSTAPD_DENY.read_text(), "")
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        self.assertIn("No clients connected", self.twinfi("clients")[1])
        self.twinfi("stop")
        self.assertFalse(paths.HOSTAPD_DENY.exists())

    def test_blocklist_setting_applies_to_the_running_hotspot(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        code, out, _ = self.twinfi("config", "--set", f"blocked_macs={PHONE}")
        self.assertEqual(code, 0)
        self.assertIn("Applied to the running hotspot", out)
        self.assertNotIn("Restart the hotspot", out)
        self.assertEqual(self.world["denied"], [PHONE])
        self.assertEqual(self.world["stations"], [])  # blocking also disconnects it
        self.assertEqual(self.running().blocked, [PHONE])

        self.assertEqual(self.twinfi("config", "--set", "blocked_macs=")[0], 0)
        self.assertEqual(self.world["denied"], [])
        self.assertEqual(self.running().blocked, [])
        self.twinfi("stop")

    def test_speed_limits_are_saved_in_the_profile(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "500")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_limits"], {PHONE: 500})
        self.twinfi("stop")
        self.update_world(tc=[])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.assertTrue(any(PHONE in cmd for cmd in self.world["tc"]))

        # Edited in the profile: the running hotspot follows at once.
        code, out, _ = self.twinfi("config", "--set", f"client_limits={PHONE}=800")
        self.assertEqual(code, 0)
        self.assertIn("Applied to the running hotspot", out)
        self.assertNotIn("Restart the hotspot", out)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 800)
        self.assertEqual(self.twinfi("config", "--set", "client_limits=")[0], 0)
        self.assertEqual(self.running().client_limits, {})
        self.twinfi("stop")

        # While stopped, only the saved limits change, and devices are named by MAC.
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "300")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_limits"], {PHONE: 300})
        self.assertIn(f"Removed the limit for {PHONE}", self.twinfi("clients", "unlimit", PHONE)[1])
        self.assertIsNone(self.status_json()["config"]["client_limits"])
        self.assertIn("had no limit", self.twinfi("clients", "unlimit", PHONE)[1])
        self.assertEqual(self.twinfi("clients", "limit", "phone", "300")[0], 2)

    def test_editing_another_profile_leaves_the_running_hotspot_alone(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().profile, "default")
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        code, out, _ = self.twinfi("config", "--set", f"blocked_macs={PHONE}", "--set", f"client_limits={PHONE}=500")
        self.assertEqual(code, 0)
        self.assertIn("The running hotspot uses profile 'default'", out)
        self.assertEqual(self.world.get("denied", []), [])
        self.assertEqual((self.running().blocked, self.running().client_limits), ([], {}))

        # A block made on the running network is saved in that network's profile.
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE, "--block")[0], 0)
        profiles = store.load()["profiles"]
        self.assertEqual((profiles["default"]["blocked_macs"], profiles["travel"]["blocked_macs"]), ([PHONE], [PHONE]))

        self.twinfi("stop")

    def test_guest_passes(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE, "--block")[0], 0)
        code, out, err = self.twinfi("clients", "guest", PHONE, "2h")
        self.assertEqual(code, 0, err)
        self.assertIn("until", out)
        self.assertEqual(self.running().blocked, [])  # a guest may join again
        self.assertIsNone(store.load()["blocked_macs"])
        until = datetime.fromisoformat((store.load()["guest_passes"] or {})[PHONE])
        self.assertAlmostEqual((until - datetime.now(timezone.utc)).total_seconds(), 7200, delta=60)
        self.assertIn(PHONE, self.twinfi("clients", "guest")[1])  # the passes
        self.assertEqual(self.twinfi("clients", "guest", PHONE, "off")[0], 0)
        self.assertIsNone(store.load()["guest_passes"])
        self.assertIn("No guest passes", self.twinfi("clients", "guest")[1])
        self.assertEqual(self.twinfi("clients", "guest", PHONE, "soon")[0], 2)
        # A device but no length is a usage error, not a pass of some default length.
        code, _, err = self.twinfi("clients", "guest", PHONE)
        self.assertEqual(code, 2)
        self.assertIn("Missing how long", err)
        self.assertIsNone(store.load()["guest_passes"])
        self.twinfi("stop")

    def test_a_pass_that_ended_meanwhile_is_a_block_at_start(self) -> None:
        config = store.load()
        config["guest_passes"] = {PHONE: "2026-01-01T00:00:00+00:00"}
        config["profiles"]["default"]["guest_passes"] = config["guest_passes"]
        store.save(config)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().blocked, [PHONE])
        # Saved as a block, so unblocking it works as for any block.
        self.assertEqual((store.load()["blocked_macs"], store.load()["guest_passes"]), ([PHONE], None))
        self.twinfi("stop")

    def test_a_pass_set_as_a_setting_unblocks_too(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE, "--block")[0], 0)
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        code, _, err = self.twinfi("config", "--set", f"guest_passes={PHONE}={later}")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().blocked, store.load()["blocked_macs"]), ([], None))
        self.twinfi("stop")

    def test_an_allowlist_keeps_a_guest_out(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "allowed_macs=11:22:33:44:55:66")[0], 0)
        code, _, err = self.twinfi("clients", "guest", PHONE, "2h")
        self.assertEqual(code, 2)
        self.assertIn("allowed_macs", err)
        self.assertIsNone(store.load()["guest_passes"])

    def test_the_running_hotspots_profile_cant_be_deleted(self) -> None:
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.hotspot_json()["profile"], "travel")
        self.assertEqual(self.twinfi("profile", "use", "default")[0], 0)
        code, _, err = self.twinfi("profile", "delete", "travel")
        self.assertNotEqual(code, 0)
        self.assertIn("The running hotspot uses profile 'travel'", err)
        self.assertIn("travel", store.load()["profiles"])
        self.twinfi("stop")
        self.assertEqual(self.twinfi("profile", "delete", "travel")[0], 0)

    def test_a_failed_profile_save_still_records_the_limit(self) -> None:
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE}])
        with mock.patch("twinfi_cli.config.store.save", side_effect=OSError(28, "No space left")):
            # The command may report the failed save or raise it; either way, the state below matters.
            with contextlib.suppress(OSError):
                self.twinfi("clients", "limit", PHONE, "500")
        # tc holds the limit, so the state must too, or stop and unlimit couldn't remove it.
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 500)
        self.twinfi("stop")

    def test_share_shows_the_running_network_until_a_restart(self) -> None:
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="oldpassword\n")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        # With a change that needs a restart, the password waits for it too.
        code, out, _err = self.twinfi("config", "--set", "band=bg", "--password-stdin", stdin="newpassword\n")
        self.assertIn("Restart the hotspot", out)
        self.assertEqual(self.config_json("--show-password").get("password"), "newpassword")
        join = self.join_json()
        self.assertEqual((join["password"], join["restart_needed"]), ("oldpassword", True))
        self.twinfi("stop")
        self.assertFalse(paths.JOIN_PATH.exists())
        join = self.join_json()
        self.assertEqual((join["password"], join["restart_needed"]), ("newpassword", False))

    def test_fixed_addresses_and_forwarded_ports(self) -> None:
        self.assertIn("No ports are forwarded", self.twinfi("clients", "forward")[1])
        self.assertIn("No device has a fixed address", self.twinfi("clients", "address")[1])
        self.assertEqual(self.twinfi("start")[0], 0)
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"1 {PHONE} 192.168.42.50 phone *\n")
        before = self.world["iptables"]
        first = paths.DNSMASQ_PID.read_text()

        code, out, err = self.twinfi("clients", "forward", "phone", "8080", "80")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Port 8080/tcp of this computer leads to port 80 of {PHONE}", out)
        self.assertEqual(len(self.world["iptables"]), len(before) + 2)
        self.assertTrue(any("192.168.42.50:80" in rule for rule in self.world["iptables"]))
        self.assertIn(f"dhcp-host={PHONE},192.168.42.50\n", paths.DNSMASQ_CONF.read_text())  # the address it has
        self.assertNotEqual(paths.DNSMASQ_PID.read_text(), first)  # which dnsmasq reads when it starts
        self.assertEqual(len(self.world["stations"]), 1)  # it has that address already: it stays
        self.assertIn("8080/tcp  to", self.twinfi("clients", "forward")[1])
        self.assertIn("192.168.42.50", self.twinfi("clients", "address")[1])

        # Another address: it joins again to get it, and the port follows.
        self.assertEqual(self.twinfi("clients", "address", PHONE, "60")[0], 0)
        self.assertEqual(self.world["stations"], [])
        self.assertTrue(any("192.168.42.60:80" in rule for rule in self.world["iptables"]))
        self.assertEqual(len(self.world["iptables"]), len(before) + 2)

        self.twinfi("stop")
        self.assertEqual(self.world["iptables"], [])
        self.assertEqual(self.twinfi("start")[0], 0)  # both are saved
        self.assertTrue(any("192.168.42.60:80" in rule for rule in self.world["iptables"]))
        self.assertEqual(self.twinfi("clients", "unforward", "8080")[0], 0)
        self.assertIn("wasn't forwarded", self.twinfi("clients", "unforward", "8080")[1])
        self.assertEqual(self.world["iptables"], before)
        self.assertEqual(self.twinfi("clients", "address", PHONE, "off")[0], 0)
        self.assertNotIn("dhcp-host", paths.DNSMASQ_CONF.read_text())
        self.assertIn("had no fixed address", self.twinfi("clients", "address", PHONE, "off")[1])
        self.assertEqual(self.twinfi("clients", "forward", PHONE, "http")[0], 2)

        # As settings: a device that a port leads to gets an address of its own.
        self.assertEqual(self.twinfi("config", "--set", f"port_forwards=22={PHONE}")[0], 0)
        self.assertEqual(self.status_json()["config"]["client_addresses"], {PHONE: 201})
        self.assertTrue(any("192.168.42.201:22" in rule for rule in self.world["iptables"]))
        self.twinfi("stop")
        self.assertEqual(self.world["iptables"], [])

    def test_a_fixed_address_another_device_has(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        # The address another device has now: it gives it up, or the port would lead to it.
        self.update_world(stations=[{"mac": PHONE}, {"mac": TABLET}])
        paths.DNSMASQ_LEASES.write_text(f"1 {PHONE} 192.168.42.60 phone *\n1 {TABLET} 192.168.42.70 tablet *\n")
        self.assertEqual(self.twinfi("clients", "address", PHONE, "70")[0], 0)
        self.assertEqual(self.world["stations"], [])
        self.assertEqual(paths.DNSMASQ_LEASES.read_text(), f"1 {PHONE} 192.168.42.60 phone *\n")

    def test_applying_ports_failed(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        before = self.world["iptables"]
        self.assertEqual(self.twinfi("clients", "forward", PHONE, "8080", "80")[0], 0)
        # dnsmasq doesn't start again: no port is left open, and the next try starts it.
        with mock.patch.object(supervisor.PidfileSupervisor, "start", side_effect=SetupError("no")):
            self.assertEqual(self.twinfi("clients", "address", PHONE, "61")[0], 1)
        self.assertEqual(self.world["iptables"], before)
        self.assertEqual(self.twinfi("clients", "address", PHONE, "61")[0], 0)
        self.assertTrue(supervisor.get("pidfile").running(sharing.dnsmasq_daemon()))
        self.assertTrue(any("192.168.42.61:80" in rule for rule in self.world["iptables"]))
        # A rule left though the setting is gone (that apply failed): removing it again does it.
        with mock.patch.object(hotspot, "apply_device_rules", side_effect=SetupError("no")):
            self.assertEqual(self.twinfi("clients", "unforward", "8080")[0], 1)
        self.assertEqual(self.twinfi("clients", "unforward", "8080")[0], 0)
        self.assertEqual(self.world["iptables"], before)

    def test_why_is_it_slow(self) -> None:
        self.assertEqual(self.twinfi("why-slow")[0], 3)
        self.assertEqual(
            json.loads(self.twinfi("why-slow", "--json")[1]), {"active": False, "findings": [], "speed": None}
        )
        self.twinfi("start")
        self.update_world(stations=[{"mac": PHONE, "signal": -82}])
        self.twinfi("clients", "limit", PHONE, "500")
        code, out, _err = self.twinfi("why-slow")
        self.assertEqual(code, 0)
        for text in ("has a speed limit", "own Wi-Fi is weak", "barely reaches", "One Wi-Fi card does two jobs"):
            self.assertIn(text, out)
        self.twinfi("clients", "name", PHONE, "Ana's phone")
        document = json.loads(self.twinfi("why-slow", "Ana's phone", "--json")[1])
        self.assertTrue(conforms(document, SlowJson))
        self.assertEqual((document["findings"][0]["cause"], document["findings"][0]["device"]), ("limit", PHONE))
        self.assertNotEqual(self.twinfi("why-slow", "nobody")[0], 0)
        self.assertIsNone(document["speed"])
        self.twinfi("clients", "unlimit", PHONE)
        paths.DNSMASQ_LEASES.write_text(f"0 {PHONE} 192.168.42.17 phone *\n")
        counts = iter([1_000_000, 4_000_000])
        with (
            mock.patch("twinfi_cli.net.speed.internet", return_value=94.0),
            mock.patch("twinfi_cli.net.speed.device", side_effect=lambda _ip, sent: (next(counts), sent())[0] / 1e5),
        ):
            document = json.loads(self.twinfi("why-slow", "--speed", "--json")[1])
            self.assertTrue(conforms(document, SlowJson))
            self.assertEqual(document["speed"], {"internet_mbps": 94.0, "devices": {PHONE: 10.0}, "problem": None})
            self.assertEqual(document["findings"][0]["cause"], "slow-link")
            shown = self.twinfi("why-slow", PHONE, "--speed")[1]
        self.assertIn("94 Mbit/s", shown)
        self.assertIn("40 Mbit/s over", shown)
        with mock.patch("twinfi_cli.net.speed.internet", side_effect=SetupError("No route")):
            self.assertIn("No route", "".join(self.twinfi("why-slow", "--speed")[1:]))
        with mock.patch("twinfi_cli.services.slow.findings", return_value=[]):
            self.assertIn("Nothing in the hotspot", self.twinfi("why-slow")[1])

    def test_the_network_changes_without_a_restart(self) -> None:
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="oldpassword\n")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        started = self.running().started_at
        self.update_world(stations=[{"mac": PHONE}])

        def change(*argv: str, stdin: Optional[str] = None) -> str:
            code, out, err = self.twinfi("config", *argv, stdin=stdin)
            self.assertEqual(code, 0, err)
            self.assertNotIn("Restart", out)
            self.assertEqual(self.running().started_at, started)
            return out

        self.assertIn("new name or password", change("--set", "ssid=New", "--password-stdin", stdin="newpassword\n"))
        conf = paths.HOSTAPD_CONF.read_text()
        self.assertIn("ssid2=" + b"New".hex(), conf)
        self.assertIn("channel=6\n", conf)
        self.assertEqual(self.hotspot_json()["ssid"], "New")
        join = self.join_json()
        self.assertEqual((join["ssid"], join["password"], join["restart_needed"]), ("New", "newpassword", False))
        self.assertIn("by themselves", change("--set", "hidden=yes", "--set", f"allowed_macs={PHONE}"))
        self.assertIn(f"accept_mac_file={paths.HOSTAPD_ACCEPT}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_ACCEPT.read_text(), f"{PHONE}\n")
        change("--set", f"allowed_macs={PHONE},{TABLET}")
        self.assertIn(TABLET, paths.HOSTAPD_ACCEPT.read_text())
        self.assertEqual(self.running().allowed_macs, [PHONE, TABLET])
        change("--set", "allowed_macs=")
        self.assertNotIn("accept_mac_file", paths.HOSTAPD_CONF.read_text())

        # Devices learn it as they join again.
        change("--set", "metered=yes")
        self.assertIn("ANDROID_METERED", paths.DNSMASQ_CONF.read_text())
        self.assertEqual(self.world["stations"], [])
        self.assertTrue(self.running().metered and live.METERED_NOTE in self.running().notes)

        change("--set", "security=wpa2")
        self.assertNotIn("SAE", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(self.running().security, "wpa2")
        # Whether the card can do WPA3 only a start finds out.
        self.assertIn("Restart the hotspot", self.twinfi("config", "--set", "security=auto")[1])
        # For another profile than the running one.
        self.twinfi("profile", "create", "travel")
        self.twinfi("profile", "use", "travel")
        self.assertIn("Restart the hotspot", self.twinfi("config", "--set", "ssid=Travel")[1])
        self.assertEqual(self.running().ssid, "New")

    def test_a_refused_network_change_waits_for_a_restart(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        before, state = paths.HOSTAPD_CONF.read_text(), self.running()
        keys = paths.HOSTAPD_PSKS.read_text()
        self.update_world(hostapd_keeps_config=True)
        with mock.patch("twinfi_cli.net.hostapd.time.monotonic", side_effect=itertools.count(step=10)):
            out = self.twinfi("config", "--set", "ssid=New", "--set", f"allowed_macs={PHONE}")[1]
        self.assertIn("Restart the hotspot", out)
        self.assertEqual((paths.HOSTAPD_CONF.read_text(), paths.HOSTAPD_PSKS.read_text()), (before, keys))
        self.assertEqual(self.running(), state)
        with mock.patch.object(sharing, "update_dnsmasq", side_effect=[SetupError("no"), True]) as update:
            self.assertIn("Restart the hotspot", self.twinfi("config", "--set", "metered=yes")[1])
        self.assertFalse(self.running().metered)
        self.assertEqual(update.call_count, 2)  # dnsmasq is put back as it was

    def test_a_failing_site_block_doesnt_hold_back_the_network(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        with mock.patch.object(hotspot, "apply_device_rules", side_effect=SetupError("no")):
            code, out, _err = self.twinfi("config", "--set", "ssid=New", "--set", "blocked_sites=example.com")
        self.assertNotEqual(code, 0)
        self.assertIn("new name or password", out)
        self.assertEqual(self.running().ssid, "New")

    def test_a_refused_second_start_leaves_the_network_alone(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        conf = paths.HOSTAPD_CONF.read_text()
        self.assertNotEqual(self.twinfi("start", "--password-stdin", stdin="newpassword\n")[0], 0)
        self.assertEqual(paths.HOSTAPD_CONF.read_text(), conf)

    def test_a_password_that_allows_wpa3_waits_for_a_restart(self) -> None:
        self.assertEqual(self.twinfi("config", "--password-stdin", stdin="ab" * 32 + "\n")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().security, "wpa2")
        self.assertIn("Restart the hotspot", self.twinfi("config", "--password-stdin", stdin="newpassword\n")[1])

    def test_people_with_passwords_of_their_own(self) -> None:
        self.assertIn("Everyone uses", self.twinfi("people")[1])
        self.assertEqual(self.twinfi("start")[0], 0)  # with WPA3, which can't tell passwords apart
        with mock.patch.object(hostapd, "wait_enabled", return_value=False):
            code, out, err = self.twinfi("people", "add", "Ana")
        self.assertEqual(code, 0, err)
        self.assertIn("Restart the hotspot to apply", out)
        self.assertIn("doesn't work yet", self.twinfi("people", "show", "Ana")[2])
        self.assertEqual(self.twinfi("people", "remove", "ana")[0], 0)
        self.assertNotIn("Restart", self.twinfi("config", "--set", "security=auto")[1])

        document = json.loads(self.twinfi("people", "add", "Ana", "--json")[1])
        self.assertTrue(conforms(document, PersonJson), document)
        self.assertIsNone(document["problem"])
        self.assertEqual(self.running().security, "wpa2")
        paths.PEOPLE_SEEN.unlink()
        with mock.patch("os.geteuid", return_value=1000):
            self.assertIn("sudo twinfi people", self.twinfi("people")[2])
        password = document["join"]["password"]
        self.assertNotIn(password, paths.CONFIG_PATH.read_text())
        self.assertEqual(paths.PEOPLE_PATH.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"wpa_psk_file={paths.HOSTAPD_PSKS}", paths.HOSTAPD_CONF.read_text())
        self.assertNotIn("SAE", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(paths.HOSTAPD_PSKS.stat().st_mode & 0o777, 0o600)

        # Now at once.
        self.assertIn(
            "Applied to the running", self.twinfi("people", "add", "Bo B.", "--password-stdin", stdin="bobobobo\n")[1]
        )
        self.assertIn("bobobobo", self.twinfi("people", "show", "BO b.")[1])
        self.assertIn(hostapd._key(self.running().ssid, "bobobobo"), paths.HOSTAPD_PSKS.read_text())
        self.update_world(stations=[{"mac": PHONE, "keyid": hostapd._key_id("Ana")}, {"mac": TABLET}])
        state = state_store.load()
        assert state is not None
        hotspot.note_people(state)
        self.assertEqual([c["person"] for c in self.status_json()["clients"]], ["Ana", None])
        shown = self.twinfi("people")[1]
        self.assertIn(f"Ana  {PHONE}", shown)
        self.assertIn("Bo B.\n", shown)
        code, _out, err = self.twinfi(
            "config", "--password-stdin", stdin="bobobobo\n"
        )  # then removing Bo wouldn't help
        self.assertEqual(code, 2)
        self.assertIn("as their own", err)

        for args, stdin, code in (
            (("add", "ana"), "", 2),  # there is one
            (("add", "Cy", "--password-stdin"), "bobobobo\n", 2),  # Bo's
            (("add", "Cy", "--password-stdin"), "short\n", 2),
            (("show", "Cy"), "", 2),
            (("remove", "Cy"), "", 2),
        ):
            with self.subTest(args):
                self.assertEqual(self.twinfi("people", *args, stdin=stdin)[0], code)
        self.assertEqual(self.twinfi("people", "remove", "ANA")[0], 0)
        self.assertEqual([s["mac"] for s in self.world["stations"]], [TABLET])  # only the device that used it
        self.assertEqual(self.status_json()["config"]["people"], ["Bo B."])
        self.assertNotIn("Ana", paths.PEOPLE_PATH.read_text())

        with mock.patch.object(hostapd, "reload_psks", return_value=False):
            code, _out, err = self.twinfi("people", "remove", "Bo B.")
        self.assertEqual(code, 1)
        self.assertIn("still work", err)
        self.assertEqual(self.twinfi("people", "remove", "Bo B.")[0], 2)  # says there is none, but hostapd knows now
        self.assertEqual(paths.HOSTAPD_PSKS.read_text(), "")
        self.twinfi("stop")
        self.assertFalse(paths.HOSTAPD_PSKS.exists() or paths.PEOPLE_SEEN.exists())

    def test_blocked_sites(self) -> None:
        self.assertIn("No sites are blocked", self.twinfi("sites")[1])
        hosts = "\n".join(f"0.0.0.0 ads{n}.example.com" for n in range(1500)).encode()
        self.assertEqual(self.twinfi("start")[0], 0)
        before = self.world["iptables"]
        self.update_world(stations=[{"mac": PHONE}])
        paths.DNSMASQ_LEASES.write_text(f"1 {PHONE} 192.168.42.50 phone *\n")
        self.assertEqual(self.twinfi("sites", "block", "https://www.example.org/x")[0], 0)
        self.assertIn("local=/example.org/\n", paths.DNSMASQ_CONF.read_text())
        self.assertTrue(any("--dport 53" in rule and "REDIRECT" in rule for rule in self.world["iptables"]))
        code, out, err = self.twinfi("sites", "block", "TikTok", "--device", "phone")
        self.assertEqual(code, 0, err)
        self.assertIn(f"TikTok is blocked for {PHONE}", out)
        resolver = sitefilter.daemon(0)
        self.assertTrue(supervisor.get("pidfile").running(resolver))
        self.assertNotIn("tiktok", paths.DNSMASQ_CONF.read_text())  # only for the phone

        with mock.patch.object(adlist, "_download", return_value=hosts):
            code, out, err = self.twinfi("sites", "ads", "on")
        self.assertEqual(code, 0, err)
        self.assertIn("1500 sites", out)
        self.assertIn("local=/ads7.example.com/\n", paths.DNSMASQ_CONF.read_text())
        shown = self.twinfi("sites")[1]
        for text in ("blocked (1500 sites", "Everyone  example.org", f"{PHONE}  TikTok"):
            self.assertIn(text, shown)
        ads = self.status_json()["ad_list"]
        self.assertEqual(ads and ads["names"], 1500)

        self.twinfi("stop")
        self.assertEqual(self.world["iptables"], [])
        self.assertFalse(supervisor.get("pidfile").running(resolver))
        self.assertEqual(self.twinfi("start")[0], 0)  # all of it is saved
        self.assertTrue(supervisor.get("pidfile").running(resolver))
        self.assertIn("local=/ads7.example.com/\n", paths.DNSMASQ_CONF.read_text())

        self.assertEqual(self.twinfi("sites", "ads", "off")[0], 0)
        self.assertIn("not blocked", self.twinfi("sites", "ads")[1])
        self.assertEqual(self.twinfi("sites", "unblock", "all", "--device", PHONE)[0], 0)
        self.assertIn("wasn't blocked", self.twinfi("sites", "unblock", "tiktok")[1])
        self.assertEqual(self.twinfi("config", "--set", "blocked_sites=")[0], 0)
        self.assertEqual(self.world["iptables"], before)
        self.assertFalse(supervisor.get("pidfile").running(resolver))
        self.assertNotIn("local=", paths.DNSMASQ_CONF.read_text())
        self.assertEqual(self.twinfi("sites", "ads", "maybe")[0], 2)
        self.assertEqual(self.twinfi("sites", "block", "nothing")[0], 2)

    def test_ports_do_not_wait_for_sites(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        with mock.patch.object(sitefilter, "apply", side_effect=SetupError("no")):
            self.assertEqual(self.twinfi("clients", "forward", PHONE, "8080")[0], 1)
        self.assertTrue(any("--dport 8080" in rule for rule in self.world["iptables"]))

    def test_ads_without_the_list(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("isn't downloaded yet", self.twinfi("config", "--set", "block_ads=yes")[1])
        self.twinfi("stop")
        self.assertEqual(self.twinfi("config", "--set", "block_ads=yes")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertTrue(any("the ad list isn't downloaded yet" in note for note in self.running().notes))
        self.assertIn("isn't downloaded yet", self.twinfi("sites")[1])

    def test_rules_that_fail_at_a_start_are_a_note(self) -> None:
        self.assertEqual(self.twinfi("sites", "block", "example.org")[0], 0)
        self.assertEqual(self.twinfi("clients", "forward", PHONE, "8080")[0], 0)
        with (
            mock.patch.object(sitefilter, "apply", side_effect=SetupError("no")),
            mock.patch.object(forwards, "apply", side_effect=SetupError("no")),
        ):
            self.assertEqual(self.twinfi("start")[0], 0)
        notes = " ".join(self.running().notes)
        self.assertIn("Devices may still reach blocked sites: no", notes)
        self.assertIn("No ports are forwarded: no", notes)

    def test_addresses_while_stopped(self) -> None:
        self.assertIn("an address ending in .201", self.twinfi("clients", "address", PHONE)[1])
        self.assertIn("an address ending in .201", self.twinfi("clients", "address", PHONE)[1])  # it keeps it
        self.assertEqual(self.twinfi("clients", "forward", PHONE, "5000", "--udp")[0], 0)
        self.assertEqual(self.world["iptables"], [])

    def test_unblock_while_stopped(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", f"blocked_macs={PHONE}")[0], 0)
        code, out, _ = self.twinfi("clients", "unblock", PHONE.upper())
        self.assertEqual(code, 0)
        self.assertIn(f"Unblocked {PHONE}", out)
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        self.assertIn("wasn't blocked", self.twinfi("clients", "unblock", PHONE)[1])
        code, _, err = self.twinfi("clients", "unblock", "phone")  # hostnames need a running hotspot
        self.assertEqual(code, 2)
        self.assertIn("MAC address", err)

    def test_suspend_without_a_watcher_keeps_the_start_options(self) -> None:
        self.assertEqual(self.twinfi("start", "--method", "hostapd", "--allow-disconnect")[0], 0)
        self.assertEqual(
            self.running().start_options,
            {"method": "hostapd", "interface": None, "allow_disconnect": True, "profile": "default", "wifi": "Home"},
        )
        self.assertEqual(self.twinfi("stop", "--for-resume")[0], 0)
        self.assertIsNone(self.state())
        saved = json.loads(paths.RESUME_MARKER.read_text())
        self.assertEqual(saved["method"], "hostapd")
        self.assertTrue(saved["allow_disconnect"])

        code, _, err = self.twinfi("start", "--resume")
        self.assertEqual(code, 0, err)
        self.assertFalse(paths.RESUME_MARKER.exists())
        self.assertEqual(self.running().start_options["method"], "hostapd")
        self.assertTrue(self.running().start_options["allow_disconnect"])
        self.twinfi("stop")

        # Nothing was running before sleep: the wake does nothing.
        code, out, _ = self.twinfi("start", "--resume")
        self.assertEqual(code, 0)
        self.assertIn("No hotspot to restore", out)
        self.assertIsNone(self.state())

    def test_resume_brings_back_the_same_network_after_a_profile_switch(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "ssid=Home")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.twinfi("profile", "create", "travel")[0], 0)
        self.assertEqual(self.twinfi("profile", "use", "travel")[0], 0)
        self.assertEqual(self.twinfi("config", "--set", "ssid=Travel")[0], 0)
        self.assertEqual(self.twinfi("stop", "--for-resume")[0], 0)
        code, _, err = self.twinfi("start", "--resume")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().ssid, self.running().profile), ("Home", "default"))
        self.assertIn(f"ssid2={b'Home'.hex()}", paths.HOSTAPD_CONF.read_text())
        self.assertEqual(self.status_json()["config"]["active_profile"], "travel")
        self.twinfi("stop")
        # A start of your own uses the active profile.
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().ssid, "Travel")
        self.twinfi("stop")

    def test_devices_get_the_hosts_search_domains(self) -> None:
        paths.RESOLV_CONF.parent.mkdir(parents=True, exist_ok=True)
        paths.RESOLV_CONF.write_text("nameserver 127.0.0.53\nsearch corp.example\n")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("dhcp-option=option:domain-search,corp.example", paths.DNSMASQ_CONF.read_text())
        self.twinfi("stop")

    def test_stop_finishes_with_a_damaged_firewall_record(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        saved = json.loads(paths.STATE_PATH.read_text())
        saved["firewall"] = {"backend": "ufw", "ip_forward_prev": "0"}  # no such backend
        paths.STATE_PATH.write_text(json.dumps(saved))
        code, _, err = self.twinfi("stop")
        self.assertEqual(code, 0, err)
        self.assertIn("NAT rules may remain", err)
        self.assertIsNone(self.state())

    def test_stop_holds_off_watcher_restarts_until_the_next_start(self) -> None:
        from twinfi_cli.services import hotspot

        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertTrue(paths.STOP_REQUEST.exists())
        with self.assertRaises(hotspot.StopRequested):
            hotspot.start(hotspot.StartOptions(automatic=True))
        self.assertIsNone(self.state())
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertFalse(paths.STOP_REQUEST.exists())
        self.twinfi("stop")

    def test_idle_stop(self) -> None:
        from twinfi_cli.net import clients
        from twinfi_cli.services import hotspot, watch

        # No systemd here: only the service or `twinfi run` would watch, and both commands say so.
        code, _, err = self.twinfi("config", "--set", "idle_stop=20")
        self.assertEqual(code, 0, err)
        self.assertIn("won't follow idle_stop", err)
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("idle_stop is 20 min, but nothing watches this hotspot", err)
        st = self.running()
        self.assertEqual(watch.idle_minutes(st), 20)
        self.assertFalse(clients.anyone_connected(st))
        self.assertIsNone(self.status_json()["idle_stop_at"])  # the watcher hasn't seen it idle
        state_store.save_idle_since(datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(self.status_json()["idle_stop_at"], "2026-01-02T10:20:00+00:00")
        self.assertIn("unless a device connects (idle_stop)", self.twinfi("status")[1])
        self.update_world(stations=[{"mac": PHONE}])
        self.assertTrue(clients.anyone_connected(st))
        # Time's up: the watcher stops the hotspot, and nothing automatic brings it back.
        self.assertTrue(watch.Watcher(hotspot.StartOptions())._stop_idle(20))
        self.assertIsNone(self.state())
        with self.assertRaises(hotspot.StopRequested):
            hotspot.start(hotspot.StartOptions(automatic=True))

    def test_data_cap(self) -> None:
        from twinfi_cli.services import hotspot, watch

        self.assertEqual(self.twinfi("config", "--set", "data_cap=1MB")[0], 0)
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("data_cap is 1 MB, but nothing watches this hotspot", err)
        watcher, mem = watch.Watcher(hotspot.StartOptions()), watch.Memory()

        def count(tx_bytes: int) -> None:
            self.update_world(stations=[{"mac": PHONE, "tx_bytes": tx_bytes, "rx_bytes": 1000}])
            st = self.running()
            mem.usage_checked = float("-inf")
            watcher._count_usage(st, mem)

        count(600_000)
        count(400_000)  # it reconnected: 601 kB + 401 kB, past the cap
        st = self.running()
        self.assertEqual(st.capped, [PHONE])
        self.assertEqual(st.client_limits[PHONE]["kbps"], 256)
        self.assertIn(f"flower dst_mac {PHONE} action police rate 256kbit", " | ".join(self.world["tc"]))
        (phone,) = self.status_json()["clients"]
        self.assertEqual((phone["used_bytes"], phone["capped"]), (1_002_000, True))
        self.assertEqual((phone["cap_bytes"], phone["cap_used_bytes"]), (1_000_000, 1_002_000))
        self.assertIn("(data cap)", self.twinfi("clients")[1])
        code, out, _ = self.twinfi("clients", "limit", PHONE, "5000")
        self.assertEqual(code, 0)
        self.assertIn("stays at 256 Kbps", out)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 256)
        # A larger cap lets it go, with the limit it was given.
        self.assertEqual(self.twinfi("config", "--set", "data_cap=2GB")[0], 0)
        count(400_000)
        st = self.running()
        self.assertEqual((st.capped, st.client_limits[PHONE]["kbps"]), ([], 5000))
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertFalse(paths.USAGE.exists())

    def test_clients_when_not_running(self) -> None:
        self.assertIn("not running", self.twinfi("clients")[1])
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE)[0], 1)

    def test_stale_state_is_cleaned_on_start(self) -> None:
        self.twinfi("start")
        # Simulate a crash: daemons and interface vanish, state file remains.
        self._kill_daemons()
        data = self.world
        del data["ifaces"]["wlo1_ap"]
        fakeworld.save(self.root, data)
        for child in (paths.SYSFS_NET / "wlo1_ap").glob("*"):
            child.unlink()
        (paths.SYSFS_NET / "wlo1_ap").rmdir()

        self.assertTrue(self.status_json()["stale"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("stopped unexpectedly", err)
        self.assertEqual(len(self.world["iptables"]), 7)  # old rules removed, new ones added
        self.twinfi("stop")


class MeteredTests(FakeWorldTestCase):
    world_extra = {"metered": "yes (guessed)"}

    def test_a_metered_computer_tells_devices(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("dhcp-option-force=43,ANDROID_METERED\n", paths.DNSMASQ_CONF.read_text())
        self.assertTrue(any("metered" in n for n in self.running().notes))
        hotspot_json = self.status_json()["hotspot"]
        self.assertTrue(hotspot_json and hotspot_json["metered"])  # what the watcher compares with
        self.twinfi("stop")

    def test_the_setting_overrides_the_computer(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "metered=no")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertNotIn("ANDROID_METERED", paths.DNSMASQ_CONF.read_text())
        self.assertFalse(any("metered" in n for n in self.running().notes))
        self.twinfi("stop")


class IsolateTests(FakeWorldTestCase):
    def test_devices_are_kept_apart_and_the_rule_goes_with_the_hotspot(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "isolate=yes")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("ap_isolate=1\n", self.world["hostapd_conf"])
        self.assertIn("filter FORWARD -i wlo1_ap -o wlo1_ap", " | ".join(self.world["iptables"]))
        self.assertEqual(len(self.world["iptables"]), 8)
        hotspot_json = self.status_json()["hotspot"]
        self.assertTrue(hotspot_json and hotspot_json["isolated"])
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world["iptables"], [])

    def test_off_by_default(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertNotIn("ap_isolate", self.world["hostapd_conf"])
        hotspot_json = self.status_json()["hotspot"]
        self.assertFalse(hotspot_json and hotspot_json["isolated"])
        self.twinfi("stop")


class Ipv6Tests(FakeWorldTestCase):
    world_extra = {"ipv6_uplink": True}

    def test_devices_get_ipv6_and_it_goes_with_the_hotspot(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "ipv6=yes")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("enable-ra\n", paths.DNSMASQ_CONF.read_text())
        self.assertIn("MASQUERADE", " | ".join(self.world.get("ip6tables", [])))
        hotspot_json = self.status_json()["hotspot"]
        prefix = hotspot_json["ipv6"].get("prefix", "") if hotspot_json else ""
        self.assertTrue(prefix.startswith("fd"))
        self.assertIn(f"IPv6 {prefix}", self.twinfi("status")[1])
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world.get("ip6tables"), [])
        self.assertEqual(self.world.get("addrs6"), [])
        self.assertEqual(paths.IPV6_CONF.joinpath("all", "forwarding").read_text().strip(), "0")

    def test_off_by_default(self) -> None:
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertNotIn("enable-ra", paths.DNSMASQ_CONF.read_text())
        self.assertFalse(self.world.get("ip6tables"))
        self.twinfi("stop")


class KilledStartTests(FakeWorldTestCase):
    """A start killed (kill -9) with its NAT rules in place, before it saved its state."""

    phy = "iw/ath10k_multichannel.txt"  # NetworkManager's hotspot needs a card with two stations

    def killed_start(self) -> None:
        # Nothing is undone and nothing saved, as when the process dies there.
        with (
            mock.patch.object(Transaction, "rollback"),
            mock.patch.object(dnsmasq, "render", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.twinfi("start")[0], 130)
        self.assertEqual(len(self.world["iptables"]), 7)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
        self.assertFalse(paths.STATE_PATH.exists())

    def test_the_next_start_and_stop_leave_no_rules(self) -> None:
        self.killed_start()
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(len(self.world["iptables"]), 7, "the start added a second copy of the rules")
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world["iptables"], [])
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_the_next_start_still_routes_nothing_else(self) -> None:
        self.killed_start()  # forwarding stays on, but only because of it
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(" | ".join(self.world["iptables"]).count("FORWARD ! -i wlo1_ap ! -o wlo1_ap"), 1)
        self.twinfi("stop")

    def test_stop_removes_its_rules(self) -> None:
        self.killed_start()
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world["iptables"], [])
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def assert_hostapd_left_nothing(self) -> None:
        self.assertFalse(alive(paths.HOSTAPD_PID), "hostapd still runs")
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        for path in (paths.HOSTAPD_CONF, paths.HOSTAPD_ACCEPT, paths.HOSTAPD_DENY, nm.unmanaged_conf_path()):
            self.assertFalse(path.exists(), path.name)

    def test_stop_stops_its_hostapd(self) -> None:
        self.killed_start()
        pid = paths.HOSTAPD_PID.read_text()
        self.assertTrue(alive_pid(pid))
        self.assertIn("wlo1_ap", self.world["ifaces"])
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertFalse(alive_pid(pid), "hostapd still runs")
        self.assert_hostapd_left_nothing()

    def test_a_start_with_another_method_stops_its_hostapd(self) -> None:
        self.killed_start()
        pid = paths.HOSTAPD_PID.read_text()
        self.assertEqual(self.twinfi("start", "--method", "nmcli")[0], 0)
        self.assertFalse(alive_pid(pid), "the killed start's hostapd still runs")
        self.assertFalse(paths.HOSTAPD_CONF.exists())
        self.assertEqual(self.twinfi("stop")[0], 0)

    def test_stop_deletes_the_interface_of_a_start_killed_before_hostapd_conf(self) -> None:
        with (
            mock.patch.object(Transaction, "rollback"),
            mock.patch.object(hostapd, "render", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.twinfi("start")[0], 130)
        self.assertIn("wlo1_ap", self.world["ifaces"])
        self.assertFalse(paths.HOSTAPD_CONF.exists())
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assert_hostapd_left_nothing()

    def test_stop_stops_its_dnsmasq(self) -> None:
        # Killed at the last moment: everything runs, nothing is saved.
        with (
            mock.patch.object(Transaction, "rollback"),
            mock.patch.object(state_store, "save", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.twinfi("start")[0], 130)
        pid = paths.DNSMASQ_PID.read_text()
        self.assertTrue(alive_pid(pid))
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertFalse(alive_pid(pid), "dnsmasq still runs")
        self.assertFalse(paths.DNSMASQ_CONF.exists())
        self.assert_hostapd_left_nothing()

    def test_stop_leaves_a_hostapd_it_did_not_start_alone(self) -> None:
        # Only the pidfile twinfi wrote names its hostapd: nothing found, nothing stopped.
        self.killed_start()
        pid = paths.HOSTAPD_PID.read_text()
        self.addCleanup(os.kill, int(pid), signal.SIGKILL)  # no pidfile left for _kill_daemons
        paths.HOSTAPD_PID.unlink()
        paths.HOSTAPD_CONF.unlink()
        nm.unmanaged_conf_path().unlink()
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertTrue(alive_pid(pid))
        self.assertIn("wlo1_ap", self.world["ifaces"])


class IsolateOldNetworkManagerTests(FakeWorldTestCase):
    world_extra = {"hostapd_fails": True, "nm_version": "1.26.0"}

    def test_refuses_rather_than_hosting_without_isolation(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "isolate=yes")[0], 0)
        code, _, err = self.twinfi("start")
        self.assertNotEqual(code, 0)
        self.assertIn("version 1.28", err)
        self.assertEqual(self.world["iptables"], [])
        self.assertNotIn("twinfi-hotspot", self.world["nm"])


class FallbackTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"  # NetworkManager's hotspot needs a card with two stations
    world_extra = {"hostapd_fails": True}

    def test_hostapd_failure_falls_back_to_networkmanager(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("nl80211: Could not configure driver mode", err)
        st = self.running()
        self.assertEqual(st.method, "nmcli")
        world = self.world
        self.assertEqual(world["iptables"], [])  # hostapd attempt fully rolled back
        self.assertTrue(world["nm"]["twinfi-hotspot"]["active"])
        keyfile = paths.NM_RUNTIME_KEYFILE_DIR / "twinfi-hotspot.nmconnection"
        self.assertEqual(stat.S_IMODE(keyfile.stat().st_mode), 0o600)
        self.assertIn("metered=2\n", keyfile.read_text())  # an unmetered computer

        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertNotIn("twinfi-hotspot", self.world["nm"])
        self.assertNotIn("wlo1_ap", self.world["ifaces"])

    def test_saved_speed_limits_apply_to_a_networkmanager_hotspot(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", f"client_limits={PHONE}=500")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        st = self.running()
        self.assertEqual(st.method, "nmcli")
        self.assertEqual(st.client_limits[PHONE]["kbps"], 500)
        filters = [cmd for cmd in self.world["tc"] if "filter add" in cmd]
        self.assertTrue(filters and all(f"dev {st.ap_interface} " in cmd and PHONE in cmd for cmd in filters), filters)

        # Listing, limiting and disconnecting a device and blocking a device work here too.
        self.update_world(stations=[{"mac": PHONE}])
        listed = self.clients_json()
        self.assertEqual([(c["mac"], c["limit_kbps"]) for c in listed], [(PHONE, 500)])
        self.assertEqual(self.twinfi("clients", "limit", PHONE, "800")[0], 0)
        self.assertEqual(self.running().client_limits[PHONE]["kbps"], 800)
        self.assertEqual(self.twinfi("clients", "disconnect", PHONE)[0], 0)
        self.assertEqual(self.world["stations"], [])
        code, _, err = self.twinfi("clients", "disconnect", PHONE, "--block")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().blocked, [PHONE])
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual((self.running().method, self.running().blocked), ("nmcli", [PHONE]))
        code, _, err = self.twinfi("clients", "unblock", PHONE)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.running().blocked, self.running().block_filters), ([], {}))
        self.assertIsNone(self.status_json()["config"]["blocked_macs"])
        # Fixed addresses and ports need twinfi's own DHCP and sharing, and say so.
        self.assertIn("needs hostapd or Wi-Fi Direct", self.twinfi("clients", "address", PHONE, "50")[1])
        self.update_world(tc=[])
        self.twinfi("stop")
        self.assertTrue(any("filter del" in cmd for cmd in self.world["tc"]), self.world["tc"])

    def test_method_option(self) -> None:
        code, _, err = self.twinfi("start", "--method", "hostapd")
        self.assertEqual(code, 1)
        self.assertIn("Could not start", err)


class WideChannelTests(FakeWorldTestCase):
    """WiFi on 5 GHz channel 149, where the whole 80 MHz block may host."""

    link = {"ssid": "Home", "freq": 5745}

    def setUp(self) -> None:
        super().setUp()
        self.twinfi("config", "--set", "width=wide")

    def test_width_20_turns_it_off(self) -> None:
        self.twinfi("config", "--set", "width=20")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertNotIn("ht_capab", self.world["hostapd_conf"])
        self.assertEqual(self.status_json()["config"]["width"], "20")
        self.twinfi("stop")

    def test_restart_after_trouble_uses_20mhz_and_says_so(self) -> None:
        state = hotspot.start(hotspot.StartOptions(basic_radio=True)).state
        self.assertNotIn("ht_capab", self.world["hostapd_conf"])
        self.assertTrue(any("connection dropped" in n for n in state.notes))
        self.assertFalse(state.fast)
        self.twinfi("stop")

    def test_80mhz_wifi6(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        conf = self.world["hostapd_conf"]
        self.assertIn("channel=149\n", conf)
        self.assertIn("he_oper_centr_freq_seg0_idx=155\n", conf)
        self.twinfi("stop")

    def test_hostapd_built_without_wifi6_still_gets_80mhz(self) -> None:
        self.update_world(hostapd_rejects=["ieee80211ax"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "hostapd")
        self.assertIn("vht_oper_chwidth=1\n", self.world["hostapd_conf"])
        self.twinfi("stop")


class SecurityTests(FakeWorldTestCase):
    def test_wpa3_is_offered_next_to_wpa2(self) -> None:
        code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        conf = self.world["hostapd_conf"]
        self.assertIn("wpa_key_mgmt=WPA-PSK SAE\n", conf)
        self.assertIn("ieee80211w=1\n", conf)
        self.assertEqual(self.running().security, "wpa2/wpa3")
        self.assertIn("WPA2 and WPA3", self.twinfi("status")[1])
        self.twinfi("stop")

    def test_falls_back_to_wpa2_when_hostapd_refuses_wpa3(self) -> None:
        self.update_world(hostapd_rejects=["SAE"])
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "hostapd")
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", self.world["hostapd_conf"])
        self.assertNotIn("ieee80211w", self.world["hostapd_conf"])
        self.assertEqual(self.running().security, "wpa2")
        self.assertTrue(any("didn't start with WPA3" in n for n in self.running().notes))
        self.twinfi("stop")

    def test_wpa2_only_when_the_profile_says_so(self) -> None:
        self.assertEqual(self.twinfi("config", "--set", "security=wpa2")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", self.world["hostapd_conf"])
        self.assertEqual(self.running().security, "wpa2")
        self.assertEqual(self.status_json()["config"]["security"], "wpa2")
        self.twinfi("stop")


class HostapdNeverEnablesTests(FakeWorldTestCase):
    """hostapd runs but can't bring the AP up (NetworkManager held the interface on a real
    Intel card). twinfi must not report success; it should fall back to NetworkManager."""

    phy = "iw/ath10k_multichannel.txt"  # NetworkManager's hotspot needs a card with two stations
    world_extra = {"hostapd_never_enables": True}

    def test_not_reported_live_and_falls_back(self) -> None:
        import unittest.mock as mock

        with (
            mock.patch("twinfi_cli.net.hostapd.time.sleep"),
            mock.patch("twinfi_cli.net.hostapd.time.monotonic", side_effect=itertools.count(0, 100)),
        ):
            code, out, err = self.twinfi("start")
        self.assertEqual(code, 0, err)
        self.assertIn("did not start broadcasting", err)
        self.assertEqual(self.running().method, "nmcli")
        self.assertEqual(self.world["iptables"], [])
        self.assertFalse((paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf").exists())
        self.twinfi("stop")

    def test_hostapd_only_fails_cleanly(self) -> None:
        import unittest.mock as mock

        with (
            mock.patch("twinfi_cli.net.hostapd.time.sleep"),
            mock.patch("twinfi_cli.net.hostapd.time.monotonic", side_effect=itertools.count(0, 100)),
        ):
            code, _, err = self.twinfi("start", "--method", "hostapd")
        self.assertEqual(code, 1)
        self.assertNotIn("wlo1_ap", self.world["ifaces"])
        self.assertIsNone(self.state())


class SingleRadioTests(FakeWorldTestCase):
    phy = "iw/no_combinations.txt"

    def test_requires_allow_disconnect(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("--allow-disconnect", err)

        code, out, err = self.twinfi("start", "--allow-disconnect")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.running().method, "nmcli-single")
        self.assertIn("will drop", err)
        self.assertEqual(self.twinfi("stop")[0], 0)
        self.assertEqual(self.world["ifaces"]["wlo1"]["type"], "managed")


class NetworkManagerForwardingTests(FakeWorldTestCase):
    """NetworkManager turns IPv4 forwarding on for its hotspot, and leaves it on: twinfi puts it back."""

    phy = "iw/ath10k_multichannel.txt"  # NetworkManager's hotspot needs a card with two stations

    def test_off_again_after_the_stop(self) -> None:
        for method in (["nmcli"], ["nmcli-single", "--allow-disconnect"]):
            for before in ("0", "1"):
                with self.subTest(method=method, before=before):
                    paths.IP_FORWARD.write_text(f"{before}\n")
                    code, _, err = self.twinfi("start", "--method", *method)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
                    self.assertEqual(self.twinfi("stop")[0], 0)
                    self.assertEqual(paths.IP_FORWARD.read_text().strip(), before)

    def test_off_again_after_a_failed_start(self) -> None:
        with mock.patch("twinfi_cli.net.iface.wait_for_broadcast", return_value=False):
            self.assertEqual(self.twinfi("start", "--method", "nmcli")[0], 1)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_off_again_after_a_killed_start(self) -> None:
        """Then a new start mustn't take what the killed one turned on for how this computer always is."""
        for then in (["stop"], ["start", "--method", "nmcli"], ["start"]):
            with self.subTest(then=then):
                with (
                    mock.patch.object(Transaction, "rollback"),
                    mock.patch("twinfi_cli.state.save", side_effect=KeyboardInterrupt),
                ):
                    self.assertEqual(self.twinfi("start", "--method", "nmcli")[0], 130)
                self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
                code, _, err = self.twinfi(*then)
                self.assertEqual(code, 0, err)
                self.assertNotIn("firewall record", err)
                self.twinfi("stop")
                self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
                self.assertFalse(paths.FIREWALL_SHARED.exists())


class DfsTests(FakeWorldTestCase):
    link = {"ssid": "Office", "freq": 5500}

    def test_dfs_channel_explained(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("DFS channel 100", err)
        self.assertIn("p2p: wpa_supplicant", err)  # no socket, and no D-Bus service either
        self.assertNotIn("wlo1_ap", self.world["ifaces"])


class NoIrChannelTests(FakeWorldTestCase):
    """Real case: Intel card, WiFi (a phone hotspot) on 5 GHz channel 44, which the card marks no-IR."""

    link = {"ssid": "Phone", "freq": 5220}

    def test_refused_up_front_with_workaround(self) -> None:
        code, _, err = self.twinfi("start")
        self.assertEqual(code, 1)
        self.assertIn("5 GHz channel 44", err)
        self.assertIn("2.4 GHz", err)
        self.assertNotIn("wlo1_ap", self.world["ifaces"])  # nothing was touched
        self.assertEqual(self.world["iptables"], [])

    def test_detect_warns(self) -> None:
        data = self.detect_json()
        self.assertEqual(data["verdict"]["level"], "warn")

    def test_allow_disconnect_hosts_on_an_allowed_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        code, _, err = self.twinfi("start", "--allow-disconnect")
        self.assertEqual(code, 0, err)
        st = self.running()
        self.assertEqual(st.method, "nmcli-single")
        self.assertEqual((st.band, st.channel), ("bg", 6))  # config band, least congested allowed channel
        self.twinfi("stop")


class OfflineTests(FakeWorldTestCase):
    link = None

    def test_picks_least_congested_channel(self) -> None:
        self.twinfi("config", "--set", "band=bg")
        self.assertEqual(self.twinfi("start")[0], 0)
        self.assertEqual(self.running().channel, 6)  # fake scan: ch1=80, ch6=30, ch11=75
        self.twinfi("stop")
