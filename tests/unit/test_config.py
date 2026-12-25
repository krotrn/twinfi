import json
import os
import stat
import unittest
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from tests.support import as_root, isolate_paths
from twinfi_cli.config import model, store, validate
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SettingsLost, SetupError, UsageError


class ValidateTests(unittest.TestCase):
    def test_the_first_and_last_values_allowed(self) -> None:
        for check, inside, outside in (
            (validate.ssid, ("x", "é" * 16), ("", "é" * 16 + "x")),  # 32 bytes, not characters
            (
                validate.password,
                ("a" * 8, "a" * 63, " passw~rd"),
                ("a" * 7, "a" * 64 + "g", "passw\x7frd", "pass\x1fword"),
            ),
            (validate.channel, ("1", "196"), ("0", "197")),
            (validate.device_name, ("x", "x" * 40), ("", "x" * 41)),
        ):
            for value in inside:
                self.assertEqual(check(value), value)
            for value in outside:
                with self.subTest(value), self.assertRaises(UsageError):
                    check(value)
        for number, first, last in (
            (validate.kbps, "1", "10000000"),
            (validate.idle_stop, "1", "1440"),
            (validate.data_cap, "1", "1000000"),
            (validate.pass_length, "1", "43200"),  # 30 days
        ):
            self.assertEqual((number(first), number(last)), (int(first), int(last)))
            with self.subTest(last), self.assertRaises(UsageError):
                number(str(int(last) + 1))

    def test_a_cleared_setting_goes_back_to_its_default(self) -> None:
        for key in ("hidden", "isolate", "ipv6"):
            self.assertIs(validate.profile_value(key, "none"), False)
        self.assertEqual(validate.profile_value("channel", " AUTO "), "auto")
        self.assertEqual(validate.profile_value("data_cap_period", None), "session")

    def test_band_names(self) -> None:
        self.assertEqual((validate.band_name("a"), validate.band_name("bg")), ("5 GHz", "2.4 GHz"))

    def test_ssid(self) -> None:
        self.assertEqual(validate.ssid("Home"), "Home")
        for bad in ("", "x" * 33, "a\nb", "é" * 17):
            with self.assertRaises(UsageError):
                validate.ssid(bad)

    def test_password(self) -> None:
        self.assertEqual(validate.password("12345678"), "12345678")
        self.assertEqual(validate.password("ab" * 32), "ab" * 32)  # 64 hex digits = raw PSK
        for bad in ("short", "x" * 64, "pässwörd1", "line\nbreak"):
            with self.assertRaises(UsageError):
                validate.password(bad)

    def test_band_channel_interface_profile(self) -> None:
        self.assertEqual(validate.band("a"), "a")
        self.assertEqual(validate.channel("06"), "6")
        self.assertEqual(validate.channel(" 11 "), "11")
        self.assertIsNone(validate.interface("auto"))
        self.assertEqual(validate.interface("wlx00c0ca123456"), "wlx00c0ca123456")
        self.assertEqual(validate.profile_name(" travel "), "travel")
        for fn, bad in (
            (validate.band, "6g"),
            (validate.channel, "0"),
            (validate.channel, "x"),
            (validate.channel, "²"),
            (validate.interface, "a;b"),
            (validate.profile_name, "has space"),
        ):
            with self.assertRaises(UsageError):
                fn(bad)

    def test_flag_and_macs(self) -> None:
        self.assertTrue(validate.flag("Yes"))
        self.assertFalse(validate.flag("off"))
        with self.assertRaises(UsageError):
            validate.flag("maybe")
        self.assertEqual(validate.mac("AA-BB-CC-DD-EE-FF"), "aa:bb:cc:dd:ee:ff")
        with self.assertRaises(UsageError):
            validate.mac("aa:bb:cc")
        self.assertEqual(
            validate.mac_list("AA:BB:CC:DD:EE:FF, 11-22-33-44-55-66 aa:bb:cc:dd:ee:ff"),
            ["aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"],
        )
        self.assertIsNone(validate.mac_list(" , "))
        self.assertFalse(validate.profile_value("hidden", "none"))

    def test_band_auto_is_the_default_but_a_saved_band_stays(self) -> None:
        self.assertEqual(model.normalize({})["band"], "auto")
        self.assertEqual(model.normalize({"band": "bg"})["band"], "bg")
        self.assertEqual(model.normalize({"profiles": {"default": {"band": "a"}}})["band"], "a")
        self.assertEqual(model.normalize({"band": "junk"})["band"], "auto")  # hand-edited
        for value in ("auto", "AUTO", ""):
            self.assertEqual(validate.profile_value("band", value), "auto")

    def test_width(self) -> None:
        for value, expected in (("auto", "auto"), ("WIDE", "wide"), ("20", "20"), ("none", "auto")):
            self.assertEqual(validate.profile_value("width", value), expected)
        with self.assertRaises(UsageError):
            validate.profile_value("width", "80")

    def test_security(self) -> None:
        for value, expected in (("auto", "auto"), ("WPA2", "wpa2"), ("", "auto")):
            self.assertEqual(validate.profile_value("security", value), expected)
        with self.assertRaises(UsageError):
            validate.profile_value("security", "wpa3")
        self.assertEqual(model.normalize({"ssid": "Old"})["security"], "auto")
        self.assertEqual(model.normalize({"security": "bogus"})["security"], "auto")

    def test_idle_stop(self) -> None:
        for value, expected in (("30", 30), (" 1440 ", 1440), ("off", None), ("0", None), ("no", None), ("", None)):
            self.assertEqual(validate.profile_value("idle_stop", value), expected)
        for bad in ("-5", "1441", "1.5", "soon", "٣"):
            with self.subTest(bad=bad), self.assertRaises(UsageError):
                validate.profile_value("idle_stop", bad)
        self.assertIsNone(model.normalize({})["idle_stop"])
        self.assertEqual(model.normalize({"idle_stop": 45})["idle_stop"], 45)
        for stored in ("bogus", True, -3, [5]):
            self.assertIsNone(model.normalize({"idle_stop": stored})["idle_stop"])
        self.assertEqual(model.settings_of(model.normalize({"idle_stop": 90}))["idle_stop"], 90)

    def test_device_names(self) -> None:
        self.assertEqual(validate.device_name("  Mom's phone "), "Mom's phone")
        for bad in ("", "  ", "x" * 41, "two\nlines"):
            with self.subTest(bad=bad), self.assertRaises(UsageError):
                validate.device_name(bad)
        config = model.normalize(
            {"device_names": {"AA-BB-CC-DD-EE-FF": "Phone", "bogus": "x", "11:22:33:44:55:66": ""}}
        )
        self.assertEqual(config["device_names"], {"aa:bb:cc:dd:ee:ff": "Phone"})  # the broken ones dropped
        self.assertEqual(model.normalize({"profiles": "junk"})["device_names"], {})
        self.assertTrue(model.set_device_name(config, "11:22:33:44:55:66", "Tablet"))
        self.assertFalse(model.set_device_name(config, "11:22:33:44:55:66", "Tablet"))
        model.create_profile(config, "travel")
        model.use_profile(config, "travel")  # the names belong to every profile
        self.assertEqual(config["device_names"]["11:22:33:44:55:66"], "Tablet")
        self.assertTrue(model.set_device_name(config, "aa:bb:cc:dd:ee:ff", None))
        self.assertFalse(model.set_device_name(config, "aa:bb:cc:dd:ee:ff", None))
        self.assertEqual(config["device_names"], {"11:22:33:44:55:66": "Tablet"})

    def test_metered(self) -> None:
        for value, expected in (("auto", "auto"), ("YES", "yes"), (" no", "no"), ("", "auto")):
            self.assertEqual(validate.profile_value("metered", value), expected)
        with self.assertRaises(UsageError):
            validate.profile_value("metered", "maybe")
        self.assertEqual(model.normalize({"ssid": "Old"})["metered"], "auto")
        self.assertEqual(model.normalize({"metered": "bogus"})["metered"], "auto")
        self.assertEqual(model.settings_of(model.normalize({"metered": "yes"}))["metered"], "yes")

    def test_data_cap_period(self) -> None:
        for value, expected in (("session", "session"), ("Daily", "daily"), ("", "session")):
            self.assertEqual(validate.profile_value("data_cap_period", value), expected)
        with self.assertRaises(UsageError):
            validate.profile_value("data_cap_period", "weekly")
        self.assertEqual(model.normalize({"ssid": "Old"})["data_cap_period"], "session")
        self.assertEqual(model.normalize({"data_cap_period": "hourly"})["data_cap_period"], "session")
        settings = model.settings_of(model.normalize({"data_cap_period": "daily"}))
        self.assertEqual(settings["data_cap_period"], "daily")

    def test_total_cap(self) -> None:
        self.assertEqual(validate.profile_value("total_cap", "20 GB"), 20_000)
        self.assertIsNone(validate.profile_value("total_cap", "off"))
        self.assertEqual(validate.profile_value("total_cap_action", "Stop"), "stop")
        self.assertEqual(validate.profile_value("total_cap_action", None), "slow")
        for key, bad in (("total_cap", "lots"), ("total_cap_action", "explode")):
            with self.assertRaisesRegex(UsageError, f"^{key} must"):
                validate.profile_value(key, bad)
        config = model.normalize({"total_cap": 5000, "total_cap_action": "stop"})
        self.assertEqual((config["total_cap"], config["total_cap_action"]), (5000, "stop"))
        by_hand = model.normalize({"total_cap": [], "total_cap_action": 7})
        self.assertEqual((by_hand["total_cap"], by_hand["total_cap_action"]), (None, "slow"))

    def test_client_downtime(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        value = validate.profile_value("client_downtime", f"{a.upper()}=21:00-7:00 mon-thu,sun, {b}=13:00-15:00")
        self.assertEqual(value, {a: "21:00-07:00 mon-thu,sun", b: "13:00-15:00 daily"})
        self.assertIsNone(validate.profile_value("client_downtime", ""))
        for bad in ("21:00-07:00", f"{a}=", f"{a}=21:00", f"{a}=21:00-21:00", f"{a}=21:00-07:00 someday"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("client_downtime", bad)
        stored = model.normalize({"client_downtime": {a: "21:00-07:00 daily", b: "x", "bad": 5}})
        self.assertEqual(stored["client_downtime"], {a: "21:00-07:00 daily"})
        self.assertEqual(model.normalize({"client_downtime": value})["client_downtime"], value)
        self.assertIsNone(model.normalize({"client_downtime": 5})["client_downtime"])

    def test_client_screen_time(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        value = validate.profile_value("client_screen_time", f"{a.upper()}=2h, {b}=1h30m")
        self.assertEqual(value, {a: 120, b: 90})
        self.assertIsNone(validate.profile_value("client_screen_time", ""))
        for bad in ("2h", f"{a}=", f"{a}=0", f"{a}=1d", f"{a}=24h", f"{a}=long"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("client_screen_time", bad)
        stored = model.normalize({"client_screen_time": {a: 120, b: 0, "bad": 5}})["client_screen_time"]
        self.assertEqual(stored, {a: 120})
        self.assertEqual(model.normalize({"client_screen_time": f"{a}=2h"})["client_screen_time"], {a: 120})
        for junk in ("x", 5):
            self.assertIsNone(model.normalize({"client_screen_time": junk})["client_screen_time"])

    def test_client_addresses(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        value = validate.profile_value("client_addresses", f"{a.upper()}=192.168.42.50, {b}=.7")
        self.assertEqual(value, {a: 50, b: 7})
        for bad in (a, f"{a}=1", f"{a}=255", f"{a}=x", f"{a}=1.2.50", f"{a}=50 {b}=50", f"{a}=²"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("client_addresses", bad)
        stored = model.normalize({"client_addresses": {a: 50, b: 50, "bad": 5}})["client_addresses"]
        self.assertEqual(stored, {a: 50})  # one address for two devices: the first keeps it
        self.assertIsNone(model.normalize({"client_addresses": 5})["client_addresses"])

    def test_port_forwards(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        value = validate.profile_value("port_forwards", f"8080={a.upper()}/80, 53/UDP={b}")
        self.assertEqual(value, {"8080/tcp": f"{a}/80", "53/udp": f"{b}/53"})
        self.assertEqual(model.normalize({"port_forwards": value})["port_forwards"], value)
        for bad in ("8080", f"0={a}", f"70000={a}", f"80/icmp={a}", f"80={a}/0", f"80={a}/x", f"80={a}, 80/tcp={b}"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("port_forwards", bad)

    def test_a_port_leads_to_a_fixed_address(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        config = model.normalize({})
        self.assertTrue(model.set_address(config, a, 201))
        self.assertFalse(model.set_address(config, a, 201))
        with self.assertRaisesRegex(UsageError, f"{a} has the address"):
            model.set_address(config, b, 201)
        self.assertTrue(model.set_forward(config, "22/tcp", f"{b}/22"))
        self.assertFalse(model.set_forward(config, "22/tcp", f"{b}/22"))
        self.assertEqual(config["client_addresses"], {a: 201, b: 202})  # given one, past those DHCP hands out
        self.assertTrue(model.set_forward(config, "80/tcp", f"{a}/80"))
        self.assertTrue(model.set_address(config, b, None))
        self.assertEqual(config["port_forwards"], {"80/tcp": f"{a}/80"})  # none to a device without one
        self.assertTrue(model.set_forward(config, "80/tcp", None))
        self.assertIsNone(config["port_forwards"])
        self.assertEqual(model.free_address({str(n): n for n in range(201, 255)}), 2)

    def test_no_internet_past_the_screen_time(self) -> None:
        a = "aa:bb:cc:dd:ee:ff"
        config = model.normalize({})
        self.assertTrue(model.set_screen_time(config, a, 60))
        self.assertFalse(model.set_screen_time(config, a, 60))
        profile, noon = config["profiles"]["default"], datetime(2026, 1, 1, 12, 0)
        self.assertEqual(model.offline(profile, noon), set())
        self.assertEqual(model.offline(profile, noon, {a: 3599}), set())
        self.assertEqual(model.offline(profile, noon, {a: 3600}), {a})
        self.assertTrue(model.set_screen_time(config, a, None))
        self.assertIsNone(config["client_screen_time"])

    def test_who_has_no_internet_now(self) -> None:
        a, b = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
        config = model.normalize({})
        self.assertTrue(model.set_paused(config, a, True))
        self.assertFalse(model.set_paused(config, a, True))
        self.assertTrue(model.set_downtime(config, b, "21:00-07:00 daily"))
        self.assertFalse(model.set_downtime(config, b, "21:00-07:00"))
        profile = config["profiles"]["default"]
        self.assertEqual(model.offline(profile, datetime(2026, 1, 1, 20, 59)), {a})
        self.assertEqual(model.offline(profile, datetime(2026, 1, 1, 21, 0)), {a, b})
        self.assertTrue(model.set_paused(config, a, False))
        self.assertTrue(model.set_downtime(config, b, None))
        self.assertEqual((config["paused_macs"], config["client_downtime"]), (None, None))

    def test_client_caps(self) -> None:
        value = validate.profile_value("client_caps", "AA:BB:CC:DD:EE:FF=500MB, 11:22:33:44:55:66=off")
        self.assertEqual(value, {"aa:bb:cc:dd:ee:ff": 500, "11:22:33:44:55:66": 0})
        self.assertIsNone(validate.profile_value("client_caps", ""))
        spaced = validate.profile_value("client_caps", "aa:bb:cc:dd:ee:ff=1.5 GB 11:22:33:44:55:66=2GB")
        self.assertEqual(spaced, {"aa:bb:cc:dd:ee:ff": 1500, "11:22:33:44:55:66": 2000})  # as data_cap takes it
        by_hand = model.normalize({"client_caps": "aa:bb:cc:dd:ee:ff=1.5 GB, 11:22:33:44:55:66=x"})
        self.assertEqual(by_hand["client_caps"], {"aa:bb:cc:dd:ee:ff": 1500})
        for bad in ("aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff=lots", "phone=1GB"):
            with self.assertRaises(UsageError):
                validate.profile_value("client_caps", bad)
        stored = model.normalize({"client_caps": {"AA:BB:CC:DD:EE:FF": 2000, "bad": 5, "11:22:33:44:55:66": 0}})
        self.assertEqual(stored["client_caps"], {"aa:bb:cc:dd:ee:ff": 2000, "11:22:33:44:55:66": 0})
        self.assertIsNone(model.normalize({})["client_caps"])
        self.assertEqual(model.settings_of(stored)["client_caps"], stored["client_caps"])

    def test_set_cap(self) -> None:
        config = model.normalize({})
        model.create_profile(config, "travel")
        self.assertTrue(model.set_cap(config, "AA:BB:CC:DD:EE:FF", 500, "travel"))
        self.assertFalse(model.set_cap(config, "aa:bb:cc:dd:ee:ff", 500, "travel"))
        self.assertEqual(config["profiles"]["travel"]["client_caps"], {"aa:bb:cc:dd:ee:ff": 500})
        self.assertIsNone(config["client_caps"])  # not the active profile
        self.assertTrue(model.set_cap(config, "aa:bb:cc:dd:ee:ff", 0, "travel"))  # no cap for it
        self.assertTrue(model.set_cap(config, "aa:bb:cc:dd:ee:ff", None, "travel"))
        self.assertIsNone(config["profiles"]["travel"]["client_caps"])

    def test_pass_length(self) -> None:
        for text, minutes in (("90m", 90), ("3h", 180), ("1h30m", 90), ("2d", 2880), ("45", 45), (" 2 H ", 120)):
            self.assertEqual(validate.pass_length(text), minutes, text)
        for bad in ("0", "", "3x", "31d", "h", "-5"):
            with self.assertRaises(UsageError, msg=bad):
                validate.pass_length(bad)

    def test_guest_passes(self) -> None:
        value = validate.profile_value("guest_passes", "AA:BB:CC:DD:EE:FF=2026-01-02T10:00:00+00:00")
        self.assertEqual(value, {"aa:bb:cc:dd:ee:ff": "2026-01-02T10:00:00+00:00"})
        self.assertIsNone(validate.profile_value("guest_passes", ""))
        for bad in ("aa:bb:cc:dd:ee:ff=tomorrow", "aa:bb:cc:dd:ee:ff=2026-01-02T10:00:00"):  # no time zone
            with self.assertRaises(UsageError):
                validate.profile_value("guest_passes", bad)
        stored = model.normalize({"guest_passes": {"AA:BB:CC:DD:EE:FF": "2026-01-02T10:00:00+00:00", "x": "y"}})
        self.assertEqual(stored["guest_passes"], {"aa:bb:cc:dd:ee:ff": "2026-01-02T10:00:00+00:00"})
        self.assertEqual(model.settings_of(stored)["guest_passes"], stored["guest_passes"])
        self.assertIsNone(model.normalize({})["guest_passes"])

    def test_passes_end_in_a_block(self) -> None:
        config = model.normalize({})
        noon = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
        self.assertTrue(model.set_pass(config, "AA:BB:CC:DD:EE:FF", noon, None))
        self.assertTrue(model.set_pass(config, "11:22:33:44:55:66", noon + timedelta(hours=2), None))
        self.assertEqual(model.ended_passes(config["guest_passes"], noon - timedelta(seconds=1)), [])
        self.assertEqual(model.ended_passes(config["guest_passes"], noon), ["aa:bb:cc:dd:ee:ff"])
        self.assertEqual(model.end_passes(config, noon, None), ["aa:bb:cc:dd:ee:ff"])
        self.assertEqual(config["blocked_macs"], ["aa:bb:cc:dd:ee:ff"])
        self.assertEqual(config["guest_passes"], {"11:22:33:44:55:66": (noon + timedelta(hours=2)).isoformat()})
        self.assertEqual(model.end_passes(config, noon, None), [])
        self.assertTrue(model.set_pass(config, "11:22:33:44:55:66", None, None))  # called off
        self.assertIsNone(config["guest_passes"])

    def test_client_limits(self) -> None:
        value = validate.profile_value("client_limits", "AA:BB:CC:DD:EE:FF=8000, 11:22:33:44:55:66=500")
        self.assertEqual(value, {"aa:bb:cc:dd:ee:ff": 8000, "11:22:33:44:55:66": 500})
        self.assertIsNone(validate.profile_value("client_limits", ""))
        for bad in ("aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff=0", "aa:bb:cc:dd:ee:ff=fast", "phone=500", "x=²"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("client_limits", bad)
        # Stored as a JSON object; a hand-edited file with junk loses only that setting.
        self.assertEqual(
            model.normalize({"client_limits": {"AA:BB:CC:DD:EE:FF": 64}})["client_limits"], {"aa:bb:cc:dd:ee:ff": 64}
        )
        self.assertIsNone(model.normalize({"client_limits": {"aa:bb:cc:dd:ee:ff": -1}})["client_limits"])
        self.assertIsNone(model.normalize({"client_limits": 5})["client_limits"])

    def test_set_limit(self) -> None:
        config = model.normalize({})
        self.assertTrue(model.set_limit(config, "AA:BB:CC:DD:EE:FF", 500))
        self.assertFalse(model.set_limit(config, "aa:bb:cc:dd:ee:ff", 500))
        self.assertEqual(config["client_limits"], {"aa:bb:cc:dd:ee:ff": 500})
        with self.assertRaises(UsageError):
            model.set_limit(config, "aa:bb:cc:dd:ee:ff", 0)
        self.assertTrue(model.set_limit(config, "aa:bb:cc:dd:ee:ff", None))
        self.assertIsNone(config["client_limits"])

    def test_width_defaults_to_auto_in_existing_files(self) -> None:
        self.assertEqual(model.normalize({"ssid": "Old"})["width"], "auto")
        self.assertEqual(model.normalize({"width": 20})["width"], "20")  # hand-edited number
        self.assertEqual(model.normalize({"width": "bogus"})["width"], "auto")
        self.assertIsNone(validate.profile_value("allowed_macs", ""))

    def test_profile_value(self) -> None:
        self.assertIsNone(validate.profile_value("password", ""))
        self.assertIsNone(validate.profile_value("interface", "none"))
        with self.assertRaises(UsageError):
            validate.profile_value("ssid", "")
        with self.assertRaises(UsageError):
            validate.profile_value("bogus", "x")


class ModelTests(unittest.TestCase):
    def test_defaults_have_no_password(self) -> None:
        cfg = model.normalize({})
        self.assertIsNone(cfg["password"])
        self.assertEqual(cfg["active_profile"], "default")

    def test_data_cap(self) -> None:
        for given, mb in (("500MB", 500), ("2GB", 2000), ("1.5 gb", 1500), ("750", 750), ("1TB", 1_000_000)):
            with self.subTest(given=given):
                self.assertEqual(validate.data_cap(given), mb)
        for off in ("off", "no", "0"):
            self.assertIsNone(validate.data_cap(off))
        for bad in ("2PB", "-5", "lots", "0.4MB", "2TB", "١٠GB"):
            with self.subTest(bad=bad), self.assertRaises(UsageError):
                validate.data_cap(bad)
        self.assertIsNone(model.normalize({})["data_cap"])
        self.assertEqual(model.normalize({"data_cap": 2000})["data_cap"], 2000)
        self.assertIsNone(model.normalize({"data_cap": "bogus"})["data_cap"])  # hand-edited junk

    def test_ipv6_defaults_off(self) -> None:
        self.assertFalse(model.normalize({})["ipv6"])
        self.assertTrue(model.normalize({"ipv6": "yes"})["ipv6"])
        self.assertTrue(validate.profile_value("ipv6", "on"))

    def test_isolate_defaults_off_and_coerces(self) -> None:
        self.assertFalse(model.normalize({})["isolate"])
        self.assertTrue(model.normalize({"isolate": "yes"})["isolate"])
        self.assertFalse(model.normalize({"isolate": "bogus"})["isolate"])  # hand-edited junk
        self.assertTrue(validate.profile_value("isolate", "on"))
        with self.assertRaises(UsageError):
            validate.profile_value("isolate", "maybe")

    def test_hidden_and_allowlist_defaults_and_coercion(self) -> None:
        config = model.normalize({})
        self.assertEqual((config["hidden"], config["allowed_macs"]), (False, None))
        config = model.normalize({"hidden": "yes", "allowed_macs": ["AA:BB:CC:DD:EE:FF"]})
        self.assertEqual((config["hidden"], config["allowed_macs"]), (True, ["aa:bb:cc:dd:ee:ff"]))
        config = model.normalize({"hidden": "bogus", "allowed_macs": "not-a-mac"})  # hand-edited junk
        self.assertEqual((config["hidden"], config["allowed_macs"]), (False, None))
        self.assertIsNone(config["blocked_macs"])
        self.assertEqual(
            model.normalize({"blocked_macs": ["AA-BB-CC-DD-EE-FF"]})["blocked_macs"], ["aa:bb:cc:dd:ee:ff"]
        )
        model.set_field(config, "allowed_macs", "aa:bb:cc:dd:ee:ff")
        model.set_field(config, "hidden", "yes")
        self.assertEqual((config["hidden"], config["allowed_macs"]), (True, ["aa:bb:cc:dd:ee:ff"]))

    def test_method_and_channel_settings(self) -> None:
        config = model.normalize({})
        self.assertEqual((config["method"], config["channel"]), ("auto", "auto"))
        model.set_field(config, "method", "P2P")
        model.set_field(config, "channel", "149")
        self.assertEqual((config["method"], config["channel"]), ("p2p", "149"))
        model.set_field(config, "channel", "auto")
        model.set_field(config, "method", "")  # empty: back to the default
        self.assertEqual((config["method"], config["channel"]), ("auto", "auto"))
        self.assertEqual(validate.method("nmcli-force"), "nmcli-single")
        for bad in (("method", "magic"), ("channel", "0"), ("channel", "x")):
            with self.assertRaises(UsageError):
                model.set_field(config, *bad)
        junk = model.normalize({"method": "magic", "channel": "nope"})  # hand-edited
        self.assertEqual((junk["method"], junk["channel"]), ("auto", "auto"))

    def test_old_default_channel_means_auto(self) -> None:
        # apsta <= 0.8 wrote channel "6" without anyone choosing it, and no "method".
        self.assertEqual(model.normalize({"channel": "6"})["channel"], "auto")
        self.assertEqual(model.normalize({"channel": "11"})["channel"], "11")  # a real choice is kept
        self.assertEqual(model.normalize({"channel": "6", "method": "auto"})["channel"], "6")

    def test_legacy_top_level_values_become_default_profile(self) -> None:
        cfg = model.normalize({"ssid": "Old", "password": "changeme123", "ap_interface": "x"})
        self.assertEqual(cfg["profiles"]["default"]["ssid"], "Old")
        self.assertIsNone(cfg["password"])  # the old shared default is not a password
        self.assertNotIn("ap_interface", cfg)

    def test_invalid_active_and_names(self) -> None:
        cfg = model.normalize({"profiles": {"b": {}, " ": {}, "a": "junk"}, "active_profile": "zzz"})
        self.assertEqual(cfg["active_profile"], "a")
        self.assertEqual(model.profile_names(cfg), ["a", "b"])

    def test_profile_lifecycle(self) -> None:
        cfg = model.normalize({})
        model.set_field(cfg, "ssid", "Base")
        model.create_profile(cfg, "travel")
        self.assertEqual(cfg["profiles"]["travel"]["ssid"], "Base")
        model.use_profile(cfg, "travel")
        model.set_field(cfg, "ssid", "Road")
        self.assertEqual(cfg["ssid"], "Road")
        self.assertEqual(model.active_profile(cfg)["ssid"], "Road")
        with self.assertRaises(UsageError):
            model.delete_profile(cfg, "travel")
        model.use_profile(cfg, "default")
        model.delete_profile(cfg, "travel")
        self.assertEqual(model.profile_names(cfg), ["default"])

    def test_profile_errors(self) -> None:
        cfg = model.normalize({})
        calls: List[Callable[[], object]] = [
            lambda: model.use_profile(cfg, "nope"),
            lambda: model.create_profile(cfg, "default"),
            lambda: model.create_profile(cfg, "x", "nope"),
            lambda: model.delete_profile(cfg, "default"),
            lambda: model.delete_profile(cfg, "nope"),
        ]
        for call in calls:
            with self.assertRaises(UsageError):
                call()


class PeopleTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_names(self) -> None:
        config = model.normalize({"people": ["bo", "Ana", "ANA", "", 3]})
        self.assertEqual(config["people"], ["3", "Ana", "bo"])
        self.assertIsNone(model.normalize({"people": "Ana"})["people"])
        model.set_person(config, "ana", False)
        self.assertEqual(model.person_named(config, " BO "), "bo")
        with self.assertRaisesRegex(UsageError, "Nobody"):
            model.person_named(config, "Ana")
        with self.assertRaisesRegex(UsageError, "already"):
            model.set_person(config, "BO", True)
        model.create_profile(config, "travel")
        self.assertIsNone(config["profiles"]["travel"]["people"])  # their passwords are the other profile's

    def test_passwords_of_deleted_profiles_are_forgotten(self) -> None:
        config = model.normalize({"profiles": {"default": {}, "old": {}}})
        store.save_person(config, "old", "Ana", "anas password")
        store.save_person(config, "default", "Bo", "bos password")
        self.assertEqual(store.load_people("old"), {"Ana": "anas password"})
        del config["profiles"]["old"]
        store.save_person(config, "default", "Bo", None)
        self.assertEqual(paths.PEOPLE_PATH.read_text(), '{\n  "default": {}\n}\n')
        paths.PEOPLE_PATH.write_text("{")
        self.assertEqual(store.load_people("default"), {})


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_round_trip_splits_secrets(self) -> None:
        cfg = model.normalize({})
        model.set_field(cfg, "password", "hunter2hunter2")
        store.save(cfg)
        self.assertNotIn("hunter2hunter2", paths.CONFIG_PATH.read_text())
        self.assertEqual(stat.S_IMODE(paths.SECRETS_PATH.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(paths.CONFIG_PATH.stat().st_mode), 0o644)
        self.assertEqual(store.load()["password"], "hunter2hunter2")

    def test_missing_files_give_defaults(self) -> None:
        self.assertEqual(store.load()["ssid"], "twinfi-hotspot")

    def test_legacy_config_migrated_as_root(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text(json.dumps({"ssid": "Old", "password": "legacy-pass", "start_method": "hostapd"}))
        cfg = store.load()
        self.assertEqual(cfg["password"], "legacy-pass")
        on_disk = json.loads(paths.CONFIG_PATH.read_text())
        self.assertNotIn("password", json.dumps(on_disk))
        self.assertNotIn("start_method", on_disk)
        self.assertEqual(json.loads(paths.SECRETS_PATH.read_text())["default"], "legacy-pass")

    def test_corrupt_config_is_backed_up_not_lost(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text("{not json")
        with self.assertLogs("twinfi_cli.config.store", "WARNING") as logs:
            cfg = store.load()
        self.assertEqual(cfg["ssid"], "twinfi-hotspot")
        self.assertIn("corrupted; using defaults", logs.output[0])
        backups = list(paths.CONFIG_DIR.glob("config.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "{not json")

    def test_a_damaged_config_is_known_until_settings_are_saved(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        self.assertEqual((store.lost(), store.config_damaged()), (True, False))  # a fresh install
        store.begin_anew()
        self.assertFalse(paths.CONFIG_PATH.exists())
        paths.SECRETS_PATH.write_text(json.dumps({"default": "keep-this-1", "work": "keep-this-2"}))
        for damaged in ("{not json", "", "[]", "{}"):
            with self.subTest(damaged):
                paths.CONFIG_PATH.write_text(damaged)
                self.assertEqual((store.lost(), store.config_damaged()), (True, True))
                store.load()  # may move it aside
                self.assertEqual((store.lost(), store.config_damaged()), (True, True))
                store.begin_anew()
                self.assertEqual((store.lost(), store.config_damaged()), (False, False))
        self.assertIn("keep-this-2", paths.SECRETS_PATH.read_text())

    def test_the_defaults_do_not_replace_lost_settings_that_keep_devices_to_a_vpn(self) -> None:
        cfg = model.normalize({})
        store.save(cfg)
        paths.RUN_DIR.mkdir(parents=True, exist_ok=True)
        paths.VPN_SHARED.write_text("{}")
        store.save(cfg)  # the settings are there
        paths.CONFIG_PATH.unlink()
        with self.assertRaises(SettingsLost):
            store.save(cfg)
        self.assertFalse(paths.CONFIG_PATH.exists())

    def test_saving_over_lost_settings_keeps_a_copy_of_what_they_named(self) -> None:
        """The defaults know one profile: the passwords, people and guest networks of the others would be gone."""
        as_root(self)
        config = store.load()
        model.create_profile(config, "Home", None)
        config["profiles"]["Home"]["password"] = "homepassword"
        store.save(config)
        store.save_person(config, "Home", "Ana", "anaspassword")
        store.save_guest(config, "Home", "Guests", "guestpassword")
        files = {path: path.read_text() for path in (paths.SECRETS_PATH, paths.PEOPLE_PATH, paths.GUESTS_PATH)}

        def by_person() -> None:
            store.save_person(store.load(), "default", "Ben", "benspassword")

        def by_restore() -> None:
            store.replace(model.normalize({}), {}, {})

        def by_save() -> None:
            store.save(store.load())

        ways: Tuple[Callable[[], None], ...] = (by_save, store.begin_anew, by_person, by_restore)
        for how in ways:
            for damaged in (True, False):
                if how is store.begin_anew and not damaged:
                    continue
                with self.subTest(how=how, damaged=damaged):
                    for path, text in files.items():
                        path.write_text(text)
                    if damaged:
                        paths.CONFIG_PATH.write_text("{ damaged")
                    else:
                        paths.CONFIG_PATH.unlink()
                    how()
                    store.save(store.load())  # no copy more, as nothing is lost now
                    for path, text in files.items():
                        kept = list(paths.CONFIG_DIR.glob(f"{path.name}.lost-*"))
                        self.assertEqual([copy.read_text() for copy in kept], [text])
                        self.assertEqual(kept[0].stat().st_mode & 0o777, 0o600)
                        kept[0].unlink()

    def test_nothing_is_overwritten_without_a_whole_copy(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        text = json.dumps({"default": "keep-this-1", "work": "keep-this-2"})
        paths.SECRETS_PATH.write_text(text)
        real = os.fsync
        synced: List[str] = []

        def fsync(fd: int) -> None:
            what = Path(os.readlink(f"/proc/self/fd/{fd}"))
            synced.append("directory" if what.is_dir() else "copy" if ".lost-" in what.name else "file")
            if synced[-1] == broken:
                raise OSError(28, "No space left on device")
            real(fd)

        for broken in ("copy", "directory"):
            with self.subTest(broken), mock.patch.object(os, "fsync", fsync), self.assertRaises(SetupError) as failed:
                store.save(store.load())
            self.assertIn("No space left", failed.exception.message)
            self.assertEqual([path.name for path in paths.CONFIG_DIR.iterdir()], [paths.SECRETS_PATH.name])
            self.assertEqual(paths.SECRETS_PATH.read_text(), text)
        broken = ""
        synced.clear()
        with mock.patch.object(os, "fsync", fsync):
            store.save(store.load())
        self.assertEqual(synced[:3], ["copy", "directory", "file"])

    def test_a_first_save_copies_nothing(self) -> None:
        config = store.load()
        store.save_person(config, "default", "Ana", "anaspassword")
        store.save(config)
        self.assertEqual(sorted(p.name for p in paths.CONFIG_DIR.glob("*.lost-*")), [])

    def test_damaged_passwords_of_people_are_kept(self) -> None:
        for path in (paths.PEOPLE_PATH, paths.GUESTS_PATH, paths.SECRETS_PATH):
            with self.subTest(path.name):
                store.save(store.load())
                path.write_text("{ damaged")
                store.save_person(store.load(), "default", "Ana", "anaspassword")
                store.save_guest(store.load(), "default", "Guests", "guestpassword")
                store.save(store.load())
                (kept,) = paths.CONFIG_DIR.glob(f"{path.name}.lost-*")
                self.assertEqual(kept.read_text(), "{ damaged")
                kept.unlink()

    def test_corrupt_secrets(self) -> None:
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.SECRETS_PATH.write_text("[[[")
        with self.assertLogs("twinfi_cli.config.store", "WARNING"):
            self.assertIsNone(store.load()["password"])

    def secrets_unreadable(self) -> None:
        """Reading secrets.json fails as it does for a user who isn't root (root can read any file)."""
        real = store._read_json

        def read(path: Path) -> Optional[Dict[str, object]]:
            if path == paths.SECRETS_PATH:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        patcher = mock.patch.object(store, "_read_json", side_effect=read)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unreadable_secrets_hide_every_password(self) -> None:
        cfg = model.normalize({})
        model.set_field(cfg, "password", "abcdefgh1")
        model.create_profile(cfg, "work")
        cfg["profiles"]["work"]["password"] = "work-pass-1"
        store.save(cfg)
        self.secrets_unreadable()
        loaded = store.load()
        self.assertIsNone(loaded["password"])
        # None means "can't tell", not "no password": the GUI asks for sudo instead of showing none.
        self.assertEqual(
            {name: p["password"] for name, p in loaded["profiles"].items()}, {"default": None, "work": None}
        )

    def test_unreadable_secrets_are_not_overwritten_by_a_migration(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text(json.dumps({"ssid": "Old", "start_method": "hostapd"}))  # needs migrating
        paths.SECRETS_PATH.write_text(json.dumps({"default": "keep-this-1"}))
        self.secrets_unreadable()
        store.load()
        # Saving now would write secrets.json without the passwords it couldn't read.
        self.assertEqual(json.loads(paths.SECRETS_PATH.read_text()), {"default": "keep-this-1"})
        self.assertIn("start_method", json.loads(paths.CONFIG_PATH.read_text()))

    def test_corrupt_config_stays_in_place_for_other_users(self) -> None:
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text("{not json")
        with mock.patch("os.geteuid", return_value=1000), self.assertLogs("twinfi_cli.config.store", "WARNING"):
            self.assertEqual(store.load()["ssid"], "twinfi-hotspot")
        # Only root may move root's file aside (`twinfi status` runs unprivileged).
        self.assertEqual(paths.CONFIG_PATH.read_text(), "{not json")
        self.assertEqual(list(paths.CONFIG_DIR.glob("config.json.corrupt-*")), [])

    def test_corrupt_config_that_cannot_be_moved_still_loads(self) -> None:
        as_root(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text("{not json")
        with (
            mock.patch("os.replace", side_effect=OSError(30, "Read-only file system")),
            self.assertLogs("twinfi_cli.config.store", "WARNING") as logs,
        ):
            self.assertEqual(store.load()["ssid"], "twinfi-hotspot")
        self.assertEqual(len(logs.output), 1)  # the "corrupted" warning, not a claim it was moved
        self.assertEqual(paths.CONFIG_PATH.read_text(), "{not json")

    @unittest.skipIf(os.geteuid() == 0, "root can read any file")
    def test_unreadable_secrets_hide_password(self) -> None:
        cfg = model.normalize({})
        model.set_field(cfg, "password", "abcdefgh1")
        store.save(cfg)
        paths.SECRETS_PATH.chmod(0)
        self.assertIsNone(store.load()["password"])

    def test_generate_password(self) -> None:
        pw = validate.generate_password()
        self.assertEqual(len(pw), 16)
        validate.password(pw)
        self.assertFalse(set(pw) & set("Il1O0o"))
        self.assertNotEqual(pw, validate.generate_password())


if __name__ == "__main__":
    unittest.main()
