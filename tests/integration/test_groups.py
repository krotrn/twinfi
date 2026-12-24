"""End-to-end: groups of devices, whose limits hold for each of them."""

import json
import unittest.mock as mock
from typing import List

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli import state as state_store
from twinfi_cli.config import groups, model, store
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import clients
from twinfi_cli.schema import Settings
from twinfi_cli.services import live

TV = "11:22:33:44:55:66"
LAPTOP = "22:22:33:44:55:66"


class GroupTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def ok(self, *argv: str) -> str:
        code, out, err = self.twinfi(*argv)
        self.assertEqual(code, 0, err)
        return out + err

    def in_force(self) -> Settings:
        return groups.with_groups(store.load())

    def test_what_a_group_has_holds_for_its_devices(self) -> None:
        self.assertIn("There are no groups", self.ok("groups"))
        self.assertIn("2 devices in Kids", self.ok("groups", "add", "Kids", PHONE, TV))
        self.ok("clients", "screentime", TV, "30m")
        self.ok("clients", "downtime", TV, "20:00-08:00")
        self.ok("sites", "block", "a.com", "--device", TV)
        self.ok("groups", "screentime", "kids", "2h")
        self.ok("groups", "downtime", "Kids", "21:00-07:00", "mon-fri")
        self.ok("groups", "block", "Kids", "tiktok", "a.com")
        settings = self.in_force()
        self.assertEqual(settings["client_screen_time"], {PHONE: 120, TV: 30})
        self.assertEqual(settings["client_downtime"], {PHONE: "21:00-07:00 mon-fri", TV: "20:00-08:00 daily"})
        self.assertEqual(settings["client_blocked_sites"], {PHONE: ["tiktok", "a.com"], TV: ["a.com", "tiktok"]})
        self.assertIsNone(settings["paused_macs"])
        self.assertEqual(store.load()["client_screen_time"], {TV: 30}, "saved as the device's own")
        self.assertIn("Its group Kids has 2 h a day", self.ok("clients", "screentime", TV, "off"))
        self.assertIn("Its group Kids has downtime", self.ok("clients", "downtime", TV, "off"))
        self.ok("clients", "name", PHONE, "Mia's phone")
        listed = self.ok("groups")
        for text in ("Mia's phone, " + TV, "21:00-07:00 mon-fri", "2 h a day for each", "TikTok, a.com"):
            self.assertIn(text, listed)

        self.ok("groups", "unblock", "Kids", "tiktok")
        self.assertEqual(self.in_force()["client_blocked_sites"], {PHONE: ["a.com"], TV: ["a.com"]})
        self.ok("groups", "unblock", "Kids", "all")
        self.ok("groups", "screentime", "Kids", "off")
        self.ok("groups", "downtime", "Kids", "off")
        self.assertEqual(self.in_force()["client_blocked_sites"], {TV: ["a.com"]})
        self.assertIsNone(self.in_force()["client_screen_time"])
        self.assertIsNone(self.in_force()["client_downtime"])

    def test_a_running_hotspot_follows(self) -> None:
        self.ok("groups", "add", "Kids", PHONE)
        self.ok("start")
        self.update_world(stations=[{"mac": PHONE}])
        self.assertIn("no internet until", self.ok("groups", "pause", "Kids"))
        self.assertEqual(list(self.running().paused), [PHONE])
        self.assertTrue(self.status_json()["clients"][0]["paused"])
        self.assertIn("Its group Kids is paused", self.ok("clients", "resume", PHONE))
        self.assertEqual(list(self.running().paused), [PHONE])
        self.ok("groups", "remove", "Kids", PHONE)
        self.assertEqual(self.running().paused, {})
        self.ok("groups", "add", "Kids", PHONE)
        self.assertEqual(list(self.running().paused), [PHONE], "joined a paused group")
        self.ok("groups", "resume", "Kids")
        self.assertEqual(self.running().paused, {})

        self.ok("groups", "screentime", "Kids", "1h")
        with mock.patch.object(state_store, "load_screen_time", return_value={PHONE: 3600}):
            client = self.status_json()["clients"][0]
            self.assertEqual(client["screen_time_seconds"], 3600)
            live.apply_paused()
        self.assertEqual(list(self.running().paused), [PHONE])

        self.ok("groups", "block", "Kids", "tiktok")
        self.assertTrue(list(self.root.glob("run/dnsmasq-sites*.conf")), "nothing blocks the site")
        self.ok("groups", "remove", "Kids")
        self.assertEqual(self.running().paused, {})
        self.assertFalse(list(self.root.glob("run/dnsmasq-sites*.conf")))
        self.assertIsNone(self.status_json()["config"]["device_groups"])

    def test_a_pause_that_cannot_be_done(self) -> None:
        self.ok("groups", "add", "Kids", PHONE)
        self.ok("start")
        with mock.patch.object(clients, "pause", side_effect=SetupError("This kernel can't.")):
            code, out, err = self.twinfi("groups", "pause", "Kids")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("This kernel can't", err)
        self.assertEqual(store.load()["device_groups"], {"Kids": {**groups.new(), "devices": [PHONE]}})

    def test_only_sites_concern_the_dns(self) -> None:
        self.ok("groups", "add", "Kids", PHONE)
        self.ok("start")
        with mock.patch.object(live, "apply_device_rules", side_effect=SetupError("no nftables")):
            self.ok("groups", "pause", "Kids")
            self.ok("groups", "add", "Kids", TV)
            self.assertIn("no nftables", self.twinfi("groups", "block", "Kids", "tiktok")[2])
            self.assertIn("no nftables", self.twinfi("groups", "remove", "Kids", TV)[2])

    def test_a_device_is_in_one_group(self) -> None:
        self.ok("groups", "add", "Kids", PHONE, TV)
        self.assertIn(f"{TV} was in Kids", self.ok("groups", "add", "Guests", TV))
        self.ok("groups", "add", "KIDS", PHONE)
        self.ok("groups", "add", "Empty")
        found = store.load()["device_groups"] or {}
        self.assertEqual(
            {name: g["devices"] for name, g in found.items()}, {"Kids": [PHONE], "Guests": [TV], "Empty": []}
        )
        self.assertIn("wasn't in Kids", self.ok("groups", "remove", "Kids", TV))

    def test_what_cannot_be_done(self) -> None:
        self.assertIn("no group called 'Kids'", self.twinfi("groups", "pause", "Kids")[2])
        self.ok("groups", "add", "Kids")
        for args in (
            ("add", " "),
            ("remove", "Other"),
            ("block", "Kids", "not a site"),
            ("screentime", "Kids", "2d"),
            ("downtime", "Kids", "25:00-3"),
        ):
            with self.subTest(args):
                self.assertEqual(self.twinfi("groups", *args)[0], 2)
        self.assertEqual(self.twinfi("config", "--set", "device_groups=x")[0], 2)
        self.assertIn("device_groups", self.ok("config", "--json"))

    def test_a_backup_has_them(self) -> None:
        self.ok("groups", "add", "Kids", PHONE)
        self.ok("groups", "screentime", "Kids", "2h")
        before, document = store.load()["device_groups"], self.ok("backup", "-")
        self.ok("groups", "remove", "Kids")
        self.assertEqual(self.twinfi("restore", "-", stdin=document)[0], 0)
        self.assertEqual(store.load()["device_groups"], before)

    def test_a_hand_edited_file(self) -> None:
        kids = {
            "devices": [PHONE.upper(), PHONE, "x", 3],
            "paused": 1,
            "downtime": "late",
            "screen_time": "2h",
            "blocked_sites": ["TikTok", "no good", "a.com", "a.com"],
        }
        raw = {"device_groups": {"Kids": kids, "kids": {}, "": {}, "Bad": 3, "Other": {"devices": [PHONE, TV]}}}
        found = model.normalize(json.loads(json.dumps(raw)))["device_groups"]
        self.assertEqual(
            found,
            {
                "Kids": {**groups.new(), "devices": [PHONE], "screen_time": 120, "blocked_sites": ["tiktok", "a.com"]},
                "Other": {**groups.new(), "devices": [TV]},
            },
        )
        nothings: List[object] = ["Kids", [], {}, None]
        for nothing in nothings:
            self.assertIsNone(model.normalize({"device_groups": nothing})["device_groups"])
