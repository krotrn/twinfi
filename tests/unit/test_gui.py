"""GUI logic that doesn't need GTK, plus a portability check of the GTK code."""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import functools
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock as mock
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from xml.etree import ElementTree

from tests import documents
from twinfi_cli import __version__, units
from twinfi_cli.cmd import config as config_cmd
from twinfi_cli.config import groups, model, validate
from twinfi_cli.config import window as time_window
from twinfi_cli.core import shell
from twinfi_cli.core.errors import UsageError
from twinfi_cli.net import adlist
from twinfi_cli.schema import VPN_STEP, ClientJson, DeviceGroup, Finding, HotspotJson, Status, TunnelJson, VpnJson
from twinfi_cli.services import schedule
from twinfi_gui import backend, helpers
from twinfi_gui.actions import ActionQueue, Refresher
from twinfi_gui.connecting import Connecting

if TYPE_CHECKING:
    from twinfi_gui.tray.item import TrayIcon
    from twinfi_gui.tray.menu import Menu

GUI_DIR = Path(__file__).resolve().parents[2] / "twinfi_gui"
ISSUE_FORM = GUI_DIR.parent / ".github/ISSUE_TEMPLATE/bug_report.yml"


def completed(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, out, err)


class HelperTests(unittest.TestCase):
    def test_security_note_says_when_wpa3_isnt_possible(self) -> None:
        self.assertIn("WPA3 for devices", helpers.security_note("auto", "auto"))
        self.assertIn("WPA3 for devices", helpers.security_note("auto", "hostapd"))
        self.assertIn("NetworkManager method: WPA2 only", helpers.security_note("auto", "nmcli"))
        self.assertIn("won't join", helpers.security_note("wpa2", "p2p"))

    def test_rates_and_client_text(self) -> None:
        self.assertEqual(helpers.format_rate(8000), "8 Mbit/s")
        self.assertEqual(helpers.format_rate(500), "500 kbit/s")
        self.assertEqual(helpers.format_rate(None), "")
        client = documents.client("aa")
        self.assertEqual(helpers.client_title(client), "Unknown device")
        self.assertEqual(helpers.client_title(documents.client("aa", hostname="android-3f2a")), "android-3f2a")
        self.assertEqual(helpers.client_title(documents.client("aa", hostname="x", name="Mom's phone")), "Mom's phone")
        self.assertEqual(helpers.saved_device("aa", {"aa": "Tablet"}), ("Tablet", "aa"))
        self.assertEqual(helpers.saved_device("bb", {"aa": "Tablet"}), ("bb", ""))
        used = documents.client(
            "aa",
            ip="10.0.0.2",
            download_bytes=1_234_567_890,
            upload_bytes=84_213_377,
            signal_dbm=-52,
            connected_seconds=1502,
        )
        self.assertEqual(helpers.client_usage(used), "↓ 1.2 GB ↑ 84.2 MB · good signal · 25 min")
        self.assertEqual(helpers.client_usage(documents.client("aa", signal_dbm=-80)), "weak signal")
        # More than this connection: it reconnected, so the total since the start is worth saying.
        back = documents.client("aa", download_bytes=300_000_000, upload_bytes=0, used_bytes=1_800_000_000)
        self.assertEqual(helpers.client_usage(back), "↓ 300 MB ↑ 0 B · 1.8 GB since start")
        same = documents.client("aa", download_bytes=300_000_000, upload_bytes=0, used_bytes=300_000_000)
        self.assertEqual(helpers.client_usage(same), "↓ 300 MB ↑ 0 B")

    def test_hero_text(self) -> None:
        self.assertEqual(helpers.hero_text(None)[0], "Status unavailable")
        self.assertEqual(helpers.hero_text(documents.status())[0], "Hotspot is off")
        on = documents.status(hotspot=documents.hotspot(ssid="S"), clients=[documents.client("aa")])
        title, subtitle, _ = helpers.hero_text(on)
        self.assertEqual((title, subtitle), ("Hotspot is on", "S · 1 device connected"))
        used = documents.status(hotspot=documents.hotspot(ssid="S"), data_used_bytes=1_234_567_890)
        self.assertEqual(helpers.hero_text(used)[1], "S · 0 devices connected · 1.2 GB used")  # the tray's too

    def menu(self, items: Sequence[helpers.MenuItem]) -> Dict[str, helpers.MenuItem]:
        """key -> MenuItem, submenus included."""
        flat: Dict[str, helpers.MenuItem] = {}
        for item in items:
            flat[item.key] = item
            flat.update(self.menu(item.children))
        return flat

    def test_tray_state(self) -> None:
        data = documents.status(
            hotspot=documents.hotspot(ssid="S"),
            config=documents.status_config(profiles=["default", "travel"], active_profile="travel", band="a"),
            autostart=documents.autostart("systemd", enabled=True),
        )
        icon, title, body, items = helpers.tray_state(data)
        self.assertEqual(
            (icon, title, body), ("com.github.twinfi.Gtk-symbolic", "Hotspot is on", "S · 0 devices connected")
        )
        menu = self.menu(items)
        self.assertEqual((menu["toggle"].label, menu["toggle"].enabled), ("Stop Hotspot", True))
        self.assertTrue(menu["share"].visible and menu["devices"].visible)
        self.assertTrue(menu["profile:travel"].checked and not menu["profile:default"].checked)
        self.assertTrue(menu["band:a"].checked)
        self.assertFalse(menu["band:a"].enabled)  # like the window: only while the hotspot is off
        self.assertTrue(menu["autostart"].visible and menu["autostart"].checked)
        self.assertEqual(menu["autostart"].toggle, "checkmark")

        off = documents.status(config=documents.status_config(band="bg"))
        _, title, _, items = helpers.tray_state(off, busy=True)
        menu = self.menu(items)
        self.assertEqual(title, "Working…")
        self.assertEqual((menu["toggle"].label, menu["toggle"].enabled), ("Start Hotspot", False))
        self.assertFalse(menu["share"].visible or menu["devices"].visible)
        self.assertFalse(menu["profiles"].visible)  # one profile: nothing to switch
        self.assertFalse(menu["autostart"].visible)  # unknown init system
        self.assertTrue(self.menu(helpers.tray_state(off)[3])["band:a"].enabled)
        self.assertFalse(self.menu(helpers.tray_state(None)[3])["toggle"].enabled)

    def test_tray_icon_is_the_apps_own_not_a_wifi_status_icon(self) -> None:
        # A theme Wi-Fi icon in the tray looks like the network applet's.
        on = helpers.tray_state(documents.status(hotspot=documents.hotspot()))[0]
        off = helpers.tray_state(documents.status())[0]
        self.assertEqual(on, "com.github.twinfi.Gtk-symbolic")
        problem = helpers.tray_state(None)[0]  # twinfi could not report a status
        self.assertEqual(off, "com.github.twinfi.Gtk-off-symbolic")
        self.assertEqual(problem, "com.github.twinfi.Gtk-error-symbolic")
        for name in (on, off, problem):
            self.assertTrue((GUI_DIR / "data/icons/hicolor/symbolic/apps" / f"{name}.svg").is_file(), name)

    def test_tray_icons_follow_the_panel_text_colour(self) -> None:
        # Plasma recolours an icon by replacing its "current-color-scheme" stylesheet;
        # GTK recolours the fills of -symbolic icons. Both need currentColor fills only.
        import xml.etree.ElementTree as ET

        ns = "{http://www.w3.org/2000/svg}"
        for name in helpers.TRAY_ICONS:
            path = GUI_DIR / "data/icons/hicolor/symbolic/apps" / f"{name}.svg"
            root = ET.parse(path).getroot()
            styles = [s for s in root.iter(f"{ns}style") if s.get("id") == "current-color-scheme"]
            self.assertEqual(len(styles), 1, name)
            self.assertRegex(styles[0].text or "", r"\.ColorScheme-Text\s*\{\s*color:\s*#[0-9a-fA-F]{6};?\s*\}", name)
            shapes = [e for e in root.iter() if e.tag[len(ns) :] in ("path", "circle", "rect", "ellipse", "polygon")]
            self.assertTrue(shapes, name)
            for shape in shapes:
                self.assertEqual(shape.get("class"), "ColorScheme-Text", (name, shape.attrib))
                self.assertEqual(shape.get("fill"), "currentColor", (name, shape.attrib))
                self.assertIsNone(shape.get("stroke"), (name, shape.attrib))  # outlines only: fills recolour everywhere
            outside = path.read_text().replace(styles[0].text or "", "")
            self.assertNotRegex(outside, r"#[0-9a-fA-F]{3,6}\b", name)

    def fake_qrcode(self, matrix: List[List[bool]], seen: List[str]) -> types.ModuleType:
        """A qrcode module whose codes are ``matrix``; records the data it was given in ``seen``."""
        module = types.ModuleType("qrcode")

        class QRCode:
            def __init__(self, **kwargs: object) -> None:
                pass

            def add_data(self, data: str) -> None:
                seen.append(data)

            def make(self, fit: bool) -> None:
                pass

            def get_matrix(self) -> List[List[bool]]:
                return matrix

        vars(module).update(constants=SimpleNamespace(ERROR_CORRECT_M=0), QRCode=QRCode)
        return module

    def test_qr_pixels_draw_the_modules_without_pillow(self) -> None:
        seen: List[str] = []
        fake = self.fake_qrcode([[True, False], [False, True]], seen)
        with mock.patch.dict(sys.modules, {"qrcode": fake, "PIL": None, "PIL.Image": None}):
            pixels = helpers.qr_pixels("WIFI:S:N;;", scale=3)
        assert pixels is not None
        size, rgb = pixels
        self.assertEqual(seen, ["WIFI:S:N;;"])
        self.assertEqual((size, len(rgb)), (6, 6 * 6 * 3))

        def pixel(x: int, y: int) -> bytes:
            return rgb[(y * size + x) * 3 : (y * size + x) * 3 + 3]

        black, white = b"\x00\x00\x00", b"\xff\xff\xff"
        self.assertEqual([pixel(0, 0), pixel(2, 2), pixel(3, 3), pixel(5, 5)], [black] * 4)
        self.assertEqual([pixel(3, 0), pixel(5, 2), pixel(0, 3), pixel(2, 5)], [white] * 4)

    def test_qr_pixels_without_qrcode(self) -> None:
        with mock.patch.dict(sys.modules, {"qrcode": None}):
            self.assertIsNone(helpers.qr_pixels("x"))

    def test_nothing_pulls_in_pillow(self) -> None:
        # QR codes are drawn from qrcode's matrix; Pillow is no longer needed.
        root = GUI_DIR.parent
        pyproject, lock = root / "pyproject.toml", root / "uv.lock"
        if not (pyproject.is_file() and lock.is_file()):
            self.skipTest("pyproject.toml and uv.lock are not part of this tree")
        gui_extra = re.search(r"^gui = \[(.*)\]", pyproject.read_text(), re.M)
        assert gui_extra is not None
        self.assertNotIn("pil", gui_extra.group(1).lower())
        self.assertNotRegex(lock.read_text(), r'name = "pillow"')

    def test_tray_status(self) -> None:
        on, off = documents.status(hotspot=documents.hotspot()), documents.status()
        self.assertEqual(helpers.tray_status(off), "Active")  # shown unless asked otherwise
        self.assertEqual(helpers.tray_status(off, hide_when_off=True), "Passive")
        self.assertEqual(helpers.tray_status(on, hide_when_off=True), "Active")
        self.assertEqual(helpers.tray_status(off, busy=True, hide_when_off=True), "Active")
        self.assertEqual(helpers.tray_status(None, hide_when_off=True), "Active")  # status unknown: stay visible

    def test_gui_prefs(self) -> None:
        self.assertEqual(helpers.gui_prefs_path({"XDG_CONFIG_HOME": "/cfg"}), Path("/cfg/twinfi/gui.json"))
        self.assertEqual(helpers.gui_prefs_path({"HOME": "/h"}), Path("/h/.config/twinfi/gui.json"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "twinfi" / "gui.json"
            self.assertEqual(helpers.load_gui_prefs(path), {})
            helpers.save_gui_prefs({"tray_hide_when_off": True}, path)
            self.assertEqual(helpers.load_gui_prefs(path), {"tray_hide_when_off": True})
            helpers.save_gui_prefs({"guide_shown": True}, path)
            self.assertEqual(helpers.load_gui_prefs(path), {"guide_shown": True})
            path.write_text("{not json")
            self.assertEqual(helpers.load_gui_prefs(path), {})
            path.write_text("[1]")
            self.assertEqual(helpers.load_gui_prefs(path), {})
            path.write_text('{"notify_joins": false, "tray_hide_when_off": "yes"}')
            self.assertEqual(helpers.load_gui_prefs(path), {"notify_joins": False})
            known: helpers.GuiPrefs = {"notify_new_only": True, "known_devices": ["aa:00:00:00:00:01"]}
            helpers.save_gui_prefs(known, path)
            self.assertEqual(helpers.load_gui_prefs(path), known)
            with mock.patch.object(Path, "replace", side_effect=OSError(28, "No space left on device")):
                self.assertRaises(OSError, helpers.save_gui_prefs, {}, path)
            self.assertEqual(helpers.load_gui_prefs(path), known)
            path.write_text('{"known_devices": [1, "a"]}')
            self.assertEqual(helpers.load_gui_prefs(path), {"known_devices": ["a"]})
        self.assertEqual(helpers.news_choice({}), "all")
        for choice in helpers.NEWS.values:
            self.assertEqual(helpers.news_choice(helpers.with_news({}, choice)), choice)

    def test_join_tracker(self) -> None:
        phone, laptop = documents.client("aa:00:00:00:00:01", hostname="Pixel"), documents.client("aa:00:00:00:00:02")
        up = documents.hotspot()
        joins = helpers.JoinTracker()
        # Already connected when the app opens: not news.
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[phone]), 0), [])
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[phone, laptop]), 5), [laptop])
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[phone, laptop]), 10), [])
        # A quick rejoin (a restart, a phone waking up) isn't news either; a return later is.
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[laptop]), 15), [])
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[phone, laptop]), 60), [])
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[laptop]), 65), [])
        later = 60 + helpers.REJOIN_SECONDS + 1
        self.assertEqual(joins.joined(documents.status(hotspot=up, clients=[phone, laptop]), later), [phone])

    def test_join_tracker_after_a_start(self) -> None:
        phone = documents.client("aa:00:00:00:00:01")
        joins = helpers.JoinTracker()
        self.assertEqual(joins.joined(None, 0), [])  # status failed
        self.assertEqual(joins.joined(documents.status(), 5), [])  # hotspot off
        self.assertEqual(joins.joined(documents.status(hotspot=documents.hotspot()), 10), [])  # started
        self.assertEqual(joins.joined(documents.status(hotspot=documents.hotspot(), clients=[phone]), 15), [phone])

    def test_known_devices(self) -> None:
        phone, laptop, tablet, tv = (documents.client(f"aa:00:00:00:00:0{n}", hostname=f"d{n}") for n in range(1, 5))
        config = documents.status_config(device_names={tv["mac"]: "TV"})

        def on(*clients: ClientJson) -> Status:
            return documents.status(hotspot=documents.hotspot(), clients=list(clients), config=config)

        known = helpers.KnownDevices(None)
        self.assertEqual(known.new(on(phone), None), [])  # the usage history isn't read yet
        self.assertIsNone(known.macs)
        self.assertEqual(known.new(on(phone), {"2026-12-01": {laptop["mac"]: 5}}), [])  # the first time
        self.assertEqual(known.new(on(phone, laptop, tablet, tv), None), [tablet])
        self.assertEqual(known.new(on(phone, tablet), None), [])  # said once
        self.assertEqual(known.new(None, None), [])
        self.assertEqual(known.new(documents.status(), None), [])
        again = helpers.KnownDevices(known.macs)
        self.assertEqual(again.new(on(phone, laptop, tablet, tv), None), [])
        self.assertEqual(helpers.KnownDevices([]).new(on(phone), None), [phone])  # it joined while the app was closed
        again.new(on(phone), None)
        with mock.patch.object(helpers, "MAX_KNOWN_DEVICES", 1):
            self.assertEqual(again.macs, [phone["mac"]])  # who was here last, not who came last
        early = helpers.KnownDevices(None)
        early.new(documents.status(), {})  # the hotspot is off: whoever joins it is new
        self.assertEqual(early.new(on(phone), None), [phone])
        self.assertEqual(helpers.new_message([tablet]), "A new device joined the hotspot: d3")
        nameless = documents.client("aa:00:00:00:00:09")
        self.assertEqual(
            helpers.new_message([tablet, nameless]), "2 new devices joined the hotspot: d3, aa:00:00:00:00:09"
        )

    def test_groups(self) -> None:
        phone, tv = "aa:00:00:00:00:01", "aa:00:00:00:00:02"
        kids: DeviceGroup = {**groups.new(), "devices": [phone], "screen_time": 60, "downtime": "21:00-07:00 daily"}
        config = documents.status_config(
            device_groups={"Kids": kids, "Guests": groups.new()}, device_names={phone: "Phone", tv: "TV"}
        )
        client = documents.client(phone, screen_time_seconds=3600, paused=True)
        data = documents.status(hotspot=documents.hotspot(), clients=[client], config=config)
        self.assertEqual(helpers.device_group(data, phone), ("Kids", kids))
        self.assertIsNone(helpers.device_group(data, tv))
        self.assertEqual(helpers.group_newcomers(data, "Kids"), {tv: "TV"})
        self.assertEqual(helpers.group_newcomers(data, "Guests"), {phone: "Phone (now in Kids)", tv: "TV"})
        self.assertEqual((helpers.group_options(data) or helpers.NO_GROUP).values, ["", "Kids", "Guests"])
        self.assertIn("used up", helpers.internet(data, client).text)
        self.assertIn("(group Kids)", helpers.device_downtime_text(None, ("Kids", kids)))
        self.assertNotIn("Kids", helpers.device_downtime_text("20:00-08:00 daily", ("Kids", kids)))
        self.assertNotIn("Kids", helpers.screen_text(30, 60, ("Kids", kids)))
        kids["paused"] = True
        self.assertIn("Its group Kids is paused: no", helpers.internet(data, client).text)
        self.assertIn("still has internet", helpers.internet(data, {**client, "paused": False}).text)
        self.assertEqual(helpers.group_internet(groups.new())[4], None)
        times = helpers.ScreenTimeTracker()
        client["screen_time_seconds"] = 0
        times.news(data)
        client["screen_time_seconds"] = 3600
        self.assertEqual(times.news(data), ["Phone used up its screen time: no internet until midnight"])
        self.assertIsNone(helpers.group_options(documents.status()))

    def test_screen_time_tracker(self) -> None:
        mac = "aa:00:00:00:00:01"
        config = documents.status_config(client_screen_time={mac: 60}, device_names={mac: "Mia's phone"})

        def after(minutes: Optional[float], hotspot: Optional[HotspotJson] = documents.hotspot()) -> List[str]:
            seconds = None if minutes is None else int(minutes * 60)
            clients = [documents.client(mac, screen_time_seconds=seconds)]
            return times.news(documents.status(hotspot=hotspot, clients=clients, config=config))

        times = helpers.ScreenTimeTracker()
        self.assertEqual(after(55), [])  # so when the app opened: not news
        self.assertEqual(after(10), [])  # past midnight
        self.assertEqual(after(50), ["Mia's phone has 10 min of screen time left today"])
        self.assertEqual(times.news(None), [])
        self.assertEqual(after(59.5), [])
        self.assertEqual(after(60), ["Mia's phone used up its screen time: no internet until midnight"])
        self.assertEqual(after(61), [])
        self.assertEqual((after(10), after(None), after(55)), ([], [], []))
        self.assertEqual((after(10), after(10, None), after(55)), ([], [], []))  # stopped

    def test_cap_tracker(self) -> None:
        up, capped = documents.hotspot(), documents.hotspot(capped=["aa:00:00:00:00:01"])
        caps = helpers.CapTracker()
        self.assertEqual(caps.capped(None), [])  # status failed
        # Already slowed when the app opens: not news.
        self.assertEqual(caps.capped(documents.status(hotspot=capped)), [])
        self.assertEqual(caps.capped(documents.status(hotspot=up)), [])  # the cap was raised
        self.assertEqual(caps.capped(documents.status(hotspot=capped)), ["aa:00:00:00:00:01"])
        self.assertEqual(caps.capped(documents.status(hotspot=capped)), [])  # said once
        self.assertEqual(caps.capped(documents.status()), [])  # stopped
        self.assertEqual(caps.capped(documents.status(hotspot=up)), [])  # started again
        both = documents.hotspot(capped=["aa:00:00:00:00:01", "aa:00:00:00:00:02"])
        self.assertEqual(caps.capped(documents.status(hotspot=both)), ["aa:00:00:00:00:01", "aa:00:00:00:00:02"])

    def test_capped_message(self) -> None:
        phone = documents.client("aa:00:00:00:00:01", hostname="Pixel")
        config = documents.status_config(device_names={"aa:00:00:00:00:02": "TV"})
        data = documents.status(hotspot=documents.hotspot(), clients=[phone], config=config)
        self.assertEqual(helpers.capped_message(["aa:00:00:00:00:01"], data), "Pixel used its data cap and was slowed")
        self.assertEqual(
            helpers.capped_message(["aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03"], data),
            "3 devices used their data cap and were slowed: Pixel, TV, aa:00:00:00:00:03",
        )
        nameless = documents.status(hotspot=documents.hotspot(), clients=[documents.client("aa:00:00:00:00:03")])
        self.assertEqual(
            helpers.capped_message(["aa:00:00:00:00:03"], nameless),
            "aa:00:00:00:00:03 used its data cap and was slowed",
        )

    def test_joined_message(self) -> None:
        phone, other = documents.client("aa:00:00:00:00:01", hostname="Pixel"), documents.client("aa:00:00:00:00:02")
        self.assertEqual(helpers.joined_message([phone]), "Pixel joined the hotspot")
        self.assertEqual(helpers.joined_message([phone, other]), "2 devices joined the hotspot: Pixel, Unknown device")

    def test_packages_install_every_bundled_icon(self) -> None:
        root = GUI_DIR.parent
        packagings = ("debian/twinfi.install", "packaging/arch/PKGBUILD")
        if not all((root / p).is_file() for p in packagings):
            # Distribution package builds (e.g. Debian's pybuild) copy only the package and tests.
            self.skipTest("packaging files are not part of this tree")
        icons = sorted((GUI_DIR / "data/icons/hicolor").glob("*/apps/*.svg"))
        for packaging in packagings:
            text = (root / packaging).read_text()
            for icon in icons:
                self.assertIn(str(icon.relative_to(root)), text, packaging)

    def test_band_change_resets_a_channel_the_band_lacks(self) -> None:
        six = documents.status_config(channel="6")
        self.assertEqual(helpers.band_change(six, "a"), {"band": "a", "channel": "auto"})
        self.assertEqual(helpers.band_change(six, "bg"), {"band": "bg"})
        self.assertEqual(helpers.band_change(documents.status_config(), "a"), {"band": "a"})
        self.assertEqual(helpers.band_change(None, "a"), {"band": "a"})

    def test_automatic_band(self) -> None:
        self.assertEqual(helpers.BANDS.values, ["auto", "bg", "a"])
        self.assertEqual([helpers.band_label(b) for b in ("auto", "bg", "a")], ["Automatic", "2.4 GHz", "5 GHz"])
        # A fixed channel would decide the band, so choosing "automatic" drops it.
        self.assertEqual(
            helpers.band_change(documents.status_config(channel="6"), "auto"), {"band": "auto", "channel": "auto"}
        )
        self.assertLessEqual({"auto", "6", "149"}, set(helpers.channel_options("auto").values))
        config = documents.status_config(band="auto")
        menu = self.menu(helpers.tray_state(documents.status(config=config))[3])
        self.assertTrue(menu["band:auto"].checked)
        self.assertFalse(menu["band:a"].checked or menu["band:bg"].checked)

    def test_login_entry_from_nix(self) -> None:
        """The app's own PATH starts with its version in the store, which an update leaves behind."""
        with tempfile.TemporaryDirectory() as tmp:
            store, profile = Path(tmp) / "store", Path(tmp) / "profile" / "bin"
            for folder in (store / "x/bin", profile):
                folder.mkdir(parents=True)
                (folder / "twinfi-gtk").touch(0o755)
            with mock.patch.object(helpers, "NIX_STORE", f"{store}/"):
                for path, expected in (
                    (f"{store}/x/bin:{profile}", f"Exec={profile}/twinfi-gtk --background\n"),
                    (f"{store}/x/bin", "Exec=twinfi-gtk --background\n"),
                ):
                    with mock.patch.dict(os.environ, {"PATH": path}):
                        self.assertIn(expected, helpers.login_entry())

    def test_login_entry(self) -> None:
        path = helpers.login_entry_path({"XDG_CONFIG_HOME": "/cfg"})
        self.assertEqual(path, Path("/cfg/autostart/com.github.twinfi.Gtk.desktop"))
        self.assertIn("Exec=/x/twinfi-gtk --background\n", helpers.login_entry("/x/twinfi-gtk"))
        # Quoted per the Desktop Entry spec (checked against GLib's parser), else it wouldn't start.
        self.assertIn(
            'Exec="/home/me/My Apps/twinfi-gtk" --background\n', helpers.login_entry("/home/me/My Apps/twinfi-gtk")
        )
        self.assertEqual(helpers.desktop_exec_arg("/a/100%/b"), "/a/100%%/b")
        self.assertEqual(helpers.desktop_exec_arg("/a/b$c\\d"), '"/a/b\\\\$c\\\\\\\\d"')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "autostart" / "a.desktop"
            helpers.set_login_start(True, path)
            self.assertIn("--background", path.read_text())
            helpers.set_login_start(False, path)
            self.assertFalse(path.exists())
            helpers.set_login_start(False, path)  # already off

    def test_mac_list_like_the_cli(self) -> None:
        text = "AA-BB-CC-DD-EE-FF, 11:22:33:44:55:66 aa:bb:cc:dd:ee:ff"
        self.assertEqual(helpers.parse_macs(text), validate.mac_list(text))
        self.assertEqual(helpers.parse_macs("  "), [])
        with self.assertRaises(ValueError) as ctx:
            helpers.parse_macs("aa:bb:cc:dd:ee:ff, phone")
        self.assertEqual(str(ctx.exception), "phone")

    def test_deletable_profiles(self) -> None:
        config = documents.status_config(active_profile="travel", profiles=["default", "travel", "home"])
        self.assertEqual(helpers.deletable_profiles(config), ["home"])
        self.assertEqual(helpers.deletable_profiles(config, running="home"), [])
        self.assertEqual(helpers.deletable_profiles(documents.status_config()), [])

    def test_method_and_channel_choices(self) -> None:
        self.assertEqual(helpers.METHODS.values, ["auto", "hostapd", "nmcli", "p2p", "nmcli-single"])
        five = helpers.channel_options("a")
        self.assertEqual(five.at(0), helpers.Choice("auto", "Automatic (least crowded)"))
        self.assertIn(helpers.Choice("149", "Channel 149"), five.items)
        self.assertEqual(len(helpers.channel_options("bg")), 14)
        self.assertEqual(five.index("149"), 5)
        self.assertEqual(five.index("6"), 0)  # not on this band: automatic
        self.assertEqual(five.at(99).value, "auto")  # nothing selected: the first
        self.assertEqual(five.at(2**32 - 1).value, "auto")  # GTK's "no selection"

    def test_choices_word_every_cli_value(self) -> None:
        for choices, values in (
            (helpers.BANDS, validate.BANDS),
            (helpers.METHODS, validate.METHODS),
            (helpers.WIDTHS, validate.WIDTHS),
            (helpers.SECURITY, validate.SECURITY),
        ):
            self.assertEqual(choices.values, list(values))
        with self.assertRaisesRegex(ValueError, "No label for wpa3"):
            helpers.Choices.of(("auto", "wpa3"), {"auto": ("Automatic", "")})
        with self.assertRaises(ValueError):
            helpers.Choices([])
        self.assertEqual(
            helpers.security_note("auto", "p2p"), "With the Wi-Fi Direct method: WPA2 only. WPA3 needs hostapd"
        )
        self.assertEqual(helpers.security_note("wpa2", "p2p"), helpers.SECURITY.at(1).about)

    def test_uplink(self) -> None:
        data = documents.status(
            hotspot=documents.hotspot(base_interface="wlo1"),
            interfaces=[documents.interface("wlo1", "Home"), documents.interface("x", "Other")],
        )
        self.assertEqual(helpers.uplink(data), "Home")
        self.assertIsNone(helpers.uplink(documents.status(interfaces=data["interfaces"])))

    def test_capability_rows(self) -> None:
        self.assertEqual(helpers.capability_rows(None), [])
        rows = helpers.capability_rows(documents.detect(methods={"hostapd": "needs hostapd", "nmcli": "ready"}))
        # AP mode, AP+STA, independent channel, guest network, 5 GHz, then each method.
        self.assertEqual([r[2] for r in rows], [True, True, False, True, False, False, True])
        self.assertEqual(rows[5][1], "Needs hostapd")
        p2p = helpers.capability_rows(documents.detect(methods={"p2p": "ready"}))
        self.assertEqual(
            p2p[2][1:], ("Hotspot may use a different channel than your Wi-Fi (as a Wi-Fi Direct group)", True)
        )
        self.assertEqual(p2p[5][0], "Wi-Fi Direct (own channel)")
        five = helpers.capability_rows(documents.detect(documents.capability(ap_frequencies=[2437, 5745]), methods={}))
        self.assertEqual(five[-1][0], "Hotspot on 5 GHz")
        self.assertTrue(five[-1][2])
        # 6 GHz isn't 5 GHz, and twinfi can't host there.
        six = helpers.capability_rows(
            documents.detect(documents.capability(ap_frequencies=[2437, 5955, 6115]), methods={})
        )
        self.assertFalse(six[-1][2])
        self.assertEqual(helpers.band_label("a"), "5 GHz")


class SlowTests(unittest.TestCase):
    def test_what_a_finding_offers(self) -> None:
        def finding(cause: str, device: Optional[str] = None, **settings: str) -> Finding:
            return {"cause": cause, "title": "", "detail": "", "fix": "", "device": device, "settings": settings}

        self.assertEqual(helpers.finding_button(finding("band", band="a")), "Use 5 GHz")
        self.assertEqual(helpers.finding_button(finding("new", x="y")), "Change")  # one of a newer CLI
        self.assertEqual(helpers.finding_button(finding("limit", "aa:bb:cc:dd:ee:ff")), "Show Device")
        self.assertEqual(helpers.finding_button(finding("shared-radio")), "")
        self.assertNotEqual(helpers.finding_icon(finding("weak-wifi")), helpers.finding_icon(finding("new")))

    def test_the_speed(self) -> None:
        mac = "aa:bb:cc:dd:ee:ff"
        data = documents.status(config=documents.status_config(device_names={mac: "Phone"}))
        lines = helpers.speed_lines({"internet_mbps": 94.0, "devices": {mac: 40.5}, "problem": None}, data)
        self.assertEqual(lines[0], ("Internet connection", "94 Mbit/s to this computer"))
        self.assertEqual(lines[1], ("Phone", "40.5 Mbit/s over the hotspot's Wi-Fi"))
        failed = helpers.speed_lines({"internet_mbps": None, "devices": {}, "problem": "No route"}, None)
        self.assertEqual(failed, [("Internet connection", "Not measured")])
        answer = subprocess.CompletedProcess([], 0, "{}", "")
        with mock.patch.object(subprocess, "run", return_value=answer) as run:
            backend.TwinfiBackend("/usr/bin/twinfi").why_slow(speed=True)
        self.assertEqual(run.call_args[0][0][1:], ["why-slow", "--json", "--speed"])

    def test_the_answer(self) -> None:
        client = backend.TwinfiBackend("/usr/bin/twinfi")
        speed = '{"internet_mbps": 94.5, "devices": {"aa:bb:cc:dd:ee:ff": 40.0}, "problem": null}'
        measured = {"active": True, "findings": [], "speed": json.loads(speed)}
        for text, answer in (
            ('{"active": true, "findings": [], "speed": null}', {"active": True, "findings": [], "speed": None}),
            (f'{{"active": true, "findings": [], "speed": {speed}}}', measured),
            ('{"active": true}', None),
        ):
            with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, "")):
                self.assertEqual(client.why_slow(), answer)


class BackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.b = backend.TwinfiBackend("/usr/bin/twinfi")
        nothing = mock.patch.object(backend.StatusReader, "read", return_value=None)  # not this computer's own
        nothing.start()
        self.addCleanup(nothing.stop)

    def test_privileged_runs_twinfi_directly(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.assertTrue(self.b.start(allow_disconnect=True).ok)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ["pkexec", "/usr/bin/twinfi", "start"])
        self.assertIn("--allow-disconnect", argv)

    def test_password_goes_over_stdin(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.b.set_config({"ssid": "Cafe"}, "secret123")
        argv = run.call_args[0][0]
        self.assertNotIn("secret123", " ".join(argv))
        self.assertEqual(argv[2:], ["config", "--set", "ssid=Cafe", "--password-stdin"])
        self.assertEqual(run.call_args.kwargs["input"], "secret123\n")
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.b.set_config({"ssid": "Cafe"})
        self.assertIsNone(run.call_args.kwargs["input"])
        self.assertNotIn("--password-stdin", run.call_args[0][0])

    def test_network_form_as_settings(self) -> None:
        form = helpers.NetworkForm(
            ssid="Cafe",
            band="a",
            channel="157",
            width="20",
            security="wpa2",
            metered="yes",
            method="p2p",
            interface="",
            hidden=True,
            isolate=True,
            ipv6=True,
            allowed_macs=["aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"],
            idle_stop="30",
            data_cap="2000",
            data_cap_period="daily",
            total_cap="off",
            total_cap_action="slow",
        )
        changes = form.changes()
        self.assertEqual(
            changes,
            {
                "ssid": "Cafe",
                "band": "a",
                "interface": "auto",
                "hidden": "yes",
                "isolate": "yes",
                "ipv6": "yes",
                "method": "p2p",
                "channel": "157",
                "width": "20",
                "security": "wpa2",
                "metered": "yes",
                "allowed_macs": "aa:bb:cc:dd:ee:ff,11:22:33:44:55:66",
                "idle_stop": "30",
                "data_cap": "2000",
                "data_cap_period": "daily",
                "total_cap": "off",
                "total_cap_action": "slow",
            },
        )
        for key, value in changes.items():  # the CLI accepts each of them
            validate.profile_value(key, value)
        open_to_all = dataclasses.replace(
            form, interface="wlan1", hidden=False, isolate=False, allowed_macs=[]
        ).changes()
        self.assertEqual(
            (open_to_all["interface"], open_to_all["hidden"], open_to_all["isolate"]), ("wlan1", "no", "no")
        )
        self.assertEqual(open_to_all["allowed_macs"], "")  # anyone with the password
        self.assertIsNone(validate.profile_value("allowed_macs", ""))

    def test_idle_stop_options(self) -> None:
        options = helpers.idle_stop_options(None)
        self.assertEqual(options.values, ["off", "15", "30", "60", "120"])
        self.assertEqual(options.at(3).label, "After 1 h")
        kept = helpers.idle_stop_options(45)  # set with the CLI: still a choice, in order
        self.assertEqual(kept.values, ["off", "15", "30", "45", "60", "120"])
        self.assertEqual((helpers.idle_stop_value(None), helpers.idle_stop_value(45)), ("off", "45"))
        for value in kept.values:  # the CLI accepts each of them
            validate.profile_value("idle_stop", value)

    def test_data_cap_periods(self) -> None:
        self.assertEqual(helpers.DATA_CAP_PERIOD.values, ["session", "daily"])
        self.assertIn("midnight", helpers.DATA_CAP_PERIOD.at(1).about)

    def test_ipv6_note_says_which_methods_have_it(self) -> None:
        for method in ("hostapd", "p2p"):
            self.assertIn("if this computer has it", helpers.ipv6_note(method))
        self.assertIn("hostapd or Wi-Fi Direct", helpers.ipv6_note("auto"))
        for method in ("nmcli", "nmcli-single"):
            self.assertIn("IPv4 only", helpers.ipv6_note(method))

    def test_addresses(self) -> None:
        hotspot = documents.hotspot()
        hotspot["subnet"] = None
        self.assertEqual(helpers.addresses(hotspot), "")
        hotspot["subnet"] = "192.168.42.0/24"
        self.assertEqual(helpers.addresses(hotspot), "192.168.42.0/24")
        hotspot["ipv6"] = {"prefix": "fd00:1:2:3::/64"}
        self.assertEqual(helpers.addresses(hotspot), "192.168.42.0/24 · fd00:1:2:3::/64")

    def test_unwatched_note(self) -> None:
        form = helpers.NetworkForm(
            ssid="S",
            band="auto",
            channel="auto",
            width="auto",
            security="auto",
            metered="auto",
            method="auto",
            interface="",
            hidden=False,
            isolate=False,
            ipv6=False,
            allowed_macs=[],
            idle_stop="off",
            data_cap="off",
            data_cap_period="session",
            total_cap="off",
            total_cap_action="slow",
        )
        openrc = documents.autostart("openrc", enabled=True)
        self.assertIsNone(form.unwatched_note(openrc))  # nothing asks for the watcher
        capped = dataclasses.replace(form, data_cap="2000")
        self.assertIn("Data cap needs the watcher", capped.unwatched_note(openrc) or "")
        both = dataclasses.replace(capped, idle_stop="30")
        self.assertIn("Stop when unused and Data cap", both.unwatched_note(None) or "")
        self.assertIsNone(
            both.unwatched_note(documents.autostart("systemd", enabled=False))
        )  # the app's starts are watched

    def test_data_cap_options(self) -> None:
        options = helpers.data_cap_options(None)
        self.assertEqual(options.values, ["off", "500", "1000", "2000", "5000", "10000"])
        self.assertEqual(options.at(3).label, "2 GB")
        kept = helpers.data_cap_options(1500)  # set with the CLI: still a choice, in order
        self.assertEqual(kept.at(3).label, "1.5 GB")
        self.assertEqual((helpers.data_cap_value(None), helpers.data_cap_value(1500)), ("off", "1500"))
        for value in kept.values:  # the CLI accepts each of them
            validate.profile_value("data_cap", value)

    def test_schedule_window_as_the_cli_takes_it(self) -> None:
        for on, off, window in (
            ("08:00", "23:00", "08:00-23:00"),
            (" 8:00 ", "23:59", "08:00-23:59"),
            ("22:00", "6:30", "22:00-06:30"),
        ):
            with self.subTest(window):
                self.assertEqual(helpers.schedule_window(on, off), window)
                self.assertEqual(f"{time_window.parse(window, None)}", f"{window} daily")

    def test_schedule_window_says_what_is_wrong(self) -> None:
        for on, off, why in (
            ("24:00", "23:00", "24:00"),
            ("08:00", "8 pm", "8 pm"),
            ("08:60", "09:00", "08:60"),
            ("", "09:00", "HH:MM"),
            ("8:00", "08:00", "same time"),
        ):
            with self.subTest(on=on, off=off):
                with self.assertRaises(ValueError) as caught:
                    helpers.schedule_window(on, off)
                self.assertIn(why, str(caught.exception))
                with self.assertRaises(UsageError):
                    time_window.parse(f"{on}-{off}", None)

    def test_schedule_days(self) -> None:
        presets = helpers.schedule_day_options("daily")
        self.assertEqual(presets.values, ["daily", "mon-fri", "sat,sun"])
        for value in presets.values:  # as the CLI reports them, so a saved one is found
            self.assertEqual(time_window.parse("08:00-09:00", value).days, value)
        # Days set with the CLI are kept as a choice.
        own = helpers.schedule_day_options("mon,wed-fri")
        self.assertEqual(own.values, ["daily", "mon-fri", "sat,sun", "mon,wed-fri"])
        self.assertEqual(own.at(3).label, "Mon, Wed–Fri")

    def test_schedule_text(self) -> None:
        self.assertEqual(helpers.schedule_text(None), "No schedule")
        self.assertEqual(
            helpers.schedule_text({"on": "08:00", "off": "23:00", "days": "daily"}), "On 08:00–23:00, every day"
        )
        self.assertEqual(
            helpers.schedule_text({"on": "22:00", "off": "06:00", "days": "mon-fri"}),
            "On 22:00–06:00 (next day), Monday to Friday",
        )
        self.assertEqual(
            helpers.schedule_text({"on": "08:00", "off": "09:00", "days": "mon,wed-fri"}),
            "On 08:00–09:00, Mon, Wed–Fri",
        )

    def test_a_schedule_waits_for_a_scheduled_start_under_way(self) -> None:
        # Replacing or removing one waits up to APPLY_WAIT_SECONDS for it.
        calls: List[Callable[[], backend.Result]] = [
            lambda: self.b.set_schedule("08:00-23:00", "daily"),
            self.b.remove_schedule,
        ]
        for call in calls:
            with mock.patch.object(subprocess, "run", return_value=completed()) as run:
                call()
            # ... then for systemctl, after a minute or so of typing the password.
            slowest = 60 + schedule.APPLY_WAIT_SECONDS + shell.DEFAULT_TIMEOUT
            self.assertGreater(run.call_args[1]["timeout"], slowest)

    def test_device_cap_options(self) -> None:
        options = helpers.device_cap_options(None, 2000)
        self.assertEqual(options.values, ["", "off", "500", "1000", "2000", "5000", "10000"])
        self.assertEqual(options.at(0).label, "Profile's (2 GB)")
        self.assertEqual(helpers.device_cap_options(None, None).at(0).label, "Profile's (no cap)")
        # A size set with the CLI is kept as a choice, in its place.
        own = helpers.device_cap_options(1500, None)
        self.assertEqual(own.at(own.index("1500")).label, "1.5 GB")
        self.assertEqual(own.index("1500"), 4)
        for value in options.values[1:]:  # as the CLI takes them
            self.assertEqual(validate.data_cap(value), None if value == "off" else int(value))

    def test_device_cap_value(self) -> None:
        self.assertEqual([helpers.device_cap_value(mb) for mb in (None, 0, 500)], ["", "off", "500"])

    def test_device_caps_are_the_running_profiles(self) -> None:
        caps = {"aa:bb:cc:dd:ee:ff": 500}
        config = documents.status_config(profiles=["default", "travel"], client_caps=caps)
        hotspot = documents.hotspot()
        self.assertEqual(helpers.device_caps(documents.status(config=config)), caps)
        self.assertEqual(helpers.device_caps(documents.status()), {})
        # Started by an older version, by the active profile, by one deleted since (the CLI
        # then uses the active one), and by another: the status hasn't that one's caps.
        for profile, expected in ((None, caps), ("default", caps), ("gone", caps), ("travel", None)):
            with self.subTest(profile):
                hotspot["profile"] = profile
                self.assertEqual(helpers.device_caps(documents.status(hotspot=hotspot, config=config)), expected)

    def test_device_badges(self) -> None:
        badge, badges = helpers.Badge, helpers.client_badges
        plain, limited = documents.client("aa"), documents.client("aa", limit_kbps=1500)
        self.assertEqual(badges(plain), [])
        self.assertEqual(badges(limited), [badge("1.5 Mbit/s limit")])
        self.assertEqual(badges(limited, 500), [badge("1.5 Mbit/s limit"), badge("500 MB cap")])
        self.assertEqual(badges(plain, 0), [badge("No data cap")])
        # Slowed by its cap: that speed isn't a limit you set.
        slowed = documents.client("aa", limit_kbps=256, capped=True)
        self.assertEqual(badges(slowed), [badge("Data cap used, slowed to 256 kbit/s", "warning")])

    def test_the_guide_about_the_card(self) -> None:
        def about(mode: str) -> helpers.GuideCard:
            detect = documents.detect(documents.capability())
            detect["verdict"]["mode"] = mode
            return helpers.guide_card(detect)

        self.assertEqual((about("ap+sta").can_host, about("ap+sta").disconnects), (True, False))
        self.assertEqual((about("single").can_host, about("single").disconnects), (True, True))
        self.assertFalse(about("unsupported").can_host)
        detect = documents.detect(documents.capability())  # the Wi-Fi's channel can't host: the start refuses
        detect["verdict"]["warnings"] = ["Your WiFi is on 5 GHz channel 52.", "Switch to 2.4 GHz.", "Why."]
        warned = helpers.guide_card(detect)
        self.assertEqual((warned.can_host, warned.disconnects), (True, True))
        self.assertEqual(warned.text, "Your WiFi is on 5 GHz channel 52. Switch to 2.4 GHz.")
        unknown = helpers.guide_card(None)  # detect failed: the start will tell
        self.assertTrue(unknown.can_host and unknown.disconnects)

    def test_the_guide_checks_name_and_password(self) -> None:
        self.assertIsNone(helpers.guide_problem("Café", "secret123", keep=False))
        self.assertIn("1–32", helpers.guide_problem("", "secret123", keep=False) or "")
        self.assertIn("8–63", helpers.guide_problem("Café", "short", keep=True) or "")
        self.assertIn("8–63", helpers.guide_problem("Café", "", keep=False) or "")
        self.assertIsNone(helpers.guide_problem("Café", "", keep=True))  # the current one

    def test_who_gets_the_guide(self) -> None:
        new = documents.status(config=documents.status_config(ssid=helpers.DEFAULT_SSID))
        self.assertTrue(helpers.wants_guide(new, {}))
        self.assertFalse(helpers.wants_guide(new, {"guide_shown": True}))
        self.assertFalse(helpers.wants_guide(None, {}))
        self.assertFalse(helpers.wants_guide(documents.status(config=documents.status_config(ssid="Mine")), {}))
        used = documents.status_config(ssid=helpers.DEFAULT_SSID)
        used["configured"] = True  # it kept the default name
        self.assertFalse(helpers.wants_guide(documents.status(config=used), {}))
        on = documents.status(hotspot=documents.hotspot(), config=documents.status_config(ssid=helpers.DEFAULT_SSID))
        self.assertFalse(helpers.wants_guide(on, {}))
        self.assertEqual(helpers.DEFAULT_SSID, model.DEFAULT_PROFILE["ssid"])

    def test_downtime(self) -> None:
        self.assertEqual(helpers.downtime_text(None), "Its internet is on all day")
        self.assertEqual(helpers.downtime_text("21:00-07:00 daily"), "No internet 21:00–07:00, every day")
        self.assertEqual(
            helpers.downtime_text("21:00-07:00 mon-thu,sun"), "No internet 21:00–07:00, Sunday to Thursday"
        )
        self.assertEqual(helpers.downtime_text("13:00-14:00 tue"), "No internet 13:00–14:00, Tue")
        for days in helpers.downtime_day_options("tue").values:  # as the CLI takes them
            self.assertEqual(time_window.parse("08:00-09:00", days).days, days)
        self.assertEqual(helpers.downtime_times("21:00", "7:00"), "21:00-07:00")
        for on, off, why in (("late", "7:00", "isn't a time"), ("7:00", "07:00", "the same")):
            with self.assertRaisesRegex(ValueError, why):
                helpers.downtime_times(on, off)

    def test_blocked_sites(self) -> None:
        config = documents.status_config(
            profiles=["default", "travel"], blocked_sites=["a.com"], client_blocked_sites={"aa": ["tiktok"]}
        )
        hotspot = documents.hotspot(subnet="192.168.42.0/24")
        data = documents.status(hotspot=hotspot, config=config)
        self.assertEqual(helpers.blocked_sites(data, None), ["a.com"])
        self.assertEqual(helpers.blocked_sites(data, "aa"), ["tiktok"])
        self.assertEqual(helpers.blocked_sites(data, "bb"), [])
        self.assertIsNone(helpers.sites_problem(data))
        self.assertIsNone(helpers.sites_problem(documents.status(config=config)))
        hotspot["subnet"] = None
        self.assertIn("hostapd or Wi-Fi Direct", helpers.sites_problem(data) or "")
        hotspot["profile"] = "travel"
        self.assertIn("another profile (travel)", helpers.sites_problem(data) or "")
        self.assertEqual((helpers.other_profile_runs(data), helpers.sites_saved(data)), (True, {}))
        hotspot["profile"] = "default"
        self.assertEqual((helpers.other_profile_runs(data), helpers.sites_saved(data)), (False, {"aa": ["tiktok"]}))
        self.assertEqual(helpers.site_titles(["tiktok", "a.com"]), "TikTok, a.com")
        self.assertEqual(helpers.site_options([]).values[0], "")
        self.assertNotIn("tiktok", helpers.site_options(["tiktok"]).values)
        self.assertEqual(helpers.typed_site(" https://www.a.com/x "), "a.com")
        for bad in ("", "nothing", "a.com b.com"):
            with self.assertRaisesRegex(ValueError, "isn't a site"):
                helpers.typed_site(bad)
        self.assertIn("Not downloaded", helpers.ad_list_text(None))
        found = helpers.ad_list_text({"names": 91974, "updated_at": "2026-12-18T12:00:00+00:00"})
        self.assertEqual(found, "91,974 sites, downloaded 2026-12-18")

    def test_people(self) -> None:
        phone = documents.client("aa", hostname="pixel", person="Ana")
        named = documents.client("bb", hostname="ipad", person="Ana")
        config = documents.status_config(
            people=["Ana", "Bo"], profiles=["default", "travel"], device_names={"bb": "Tablet"}
        )
        hotspot = documents.hotspot()
        data = documents.status(hotspot=hotspot, clients=[phone, named, documents.client("cc")], config=config)
        self.assertEqual(helpers.people_devices(data), {"Ana": "pixel, Tablet", "Bo": ""})
        hotspot["security"] = "wpa2"
        self.assertIsNone(helpers.people_problem(data))
        self.assertIsNone(helpers.people_problem(documents.status()))
        hotspot["security"] = "wpa2/wpa3"
        self.assertIn("Restart", str(helpers.people_problem(data)))
        hotspot["method"] = "p2p"
        self.assertIn("hostapd method", str(helpers.people_problem(data)))
        hotspot["profile"] = "travel"
        self.assertIn("another profile", str(helpers.people_problem(data)))

    def test_vpns_from_a_file(self) -> None:
        def vpn(name: str, up: bool, imported: bool, wanted: bool) -> TunnelJson:
            return {"name": name, "kind": "tun", "up": up, "imported": imported, "wanted": wanted, "connecting": False}

        vpns = [vpn("a", True, True, True), vpn("b", False, True, True), vpn("c", False, True, False)]
        data = documents.status(vpns=[*vpns, vpn("tun0", True, False, False)])
        shown = helpers.vpn_files(data)
        self.assertEqual(list(shown), ["a", "b", "c"])
        self.assertEqual(shown["a"], (True, False, False, "Connected"))
        self.assertEqual(shown["b"], (False, False, True, "Connects when the hotspot runs"))
        self.assertEqual(shown["c"], (False, False, False, "Not connected"))
        data["hotspot"] = documents.hotspot()
        self.assertIn("keeps trying", helpers.vpn_files(data)["b"].about)
        data["vpns"][1]["connecting"] = True  # by a command in the terminal
        state = helpers.vpn_files(data)["b"]
        self.assertEqual((state.connecting, state.waits, state.about), (True, False, "Connecting…"))

    def test_vpn(self) -> None:
        off = documents.status(
            vpns=[
                {
                    "name": "wg0",
                    "kind": "wireguard",
                    "up": True,
                    "imported": False,
                    "wanted": False,
                    "connecting": False,
                }
            ]
        )
        self.assertEqual((helpers.vpn_state(off), helpers.vpn_problem(off)), ("Off", None))
        self.assertEqual(helpers.vpn_options(off).labels, ["The one that is connected", "wg0"])
        vpn: VpnJson = {
            "setting": "tun0",
            "devices": None,
            "state": "waiting",
            "interface": None,
            "dns": [],
            "problem": "It isn't up.",
            "hint": None,
        }
        config = documents.status_config(profiles=["default", "travel"], device_names={"bb": "TV"})
        waiting = documents.status(vpn=vpn, config=config)
        self.assertIn("tun0 (not connected)", helpers.vpn_options(waiting).labels)
        self.assertIn("when the hotspot runs", helpers.vpn_state(waiting))
        self.assertIn("until it is", str(helpers.vpn_problem(waiting)))
        hotspot = documents.hotspot(profile="default")
        data = documents.status(hotspot=hotspot, clients=[documents.client("aa", hostname="pixel")], config=config)
        data["vpn"] = vpn
        vpn["state"] = "not_applied"
        self.assertEqual(helpers.vpn_state(data), "Not applied: devices may go past it")
        self.assertIn("Not protected", str(helpers.vpn_problem(data)))
        vpn["state"] = "down"
        self.assertIn("without internet", helpers.vpn_state(data))
        self.assertIn("No internet", str(helpers.vpn_problem(data)))
        self.assertEqual(helpers.vpn_newcomers(data), {"aa": "pixel", "bb": "TV"})
        vpn.update({"state": "on", "interface": "tun0", "devices": ["aa"], "problem": "Only some addresses."})
        self.assertEqual(helpers.vpn_state(data), "1 device through tun0")
        self.assertIn("Needs attention", str(helpers.vpn_problem(data)))
        vpn.update({"problem": None, "hint": "If devices get no DNS: allow UDP."})
        found = helpers.vpn_problem(data)
        assert found is not None
        self.assertEqual(found, helpers.Problem("Worth checking", "If devices get no DNS: allow UDP.", certain=False))
        vpn["hint"] = None
        self.assertIsNone(helpers.vpn_problem(data))
        self.assertEqual(helpers.vpn_newcomers(data), {"bb": "TV"})
        hotspot["profile"] = "travel"
        self.assertEqual(helpers.vpn_state(data), "Off")
        self.assertIn("another profile", str(helpers.vpn_problem(data)))

    def test_guest_network(self) -> None:
        off = documents.status()
        self.assertEqual((helpers.guest_state(off), helpers.guest_problem(off, None)), ("Off", None))
        one_network = documents.detect(documents.capability(guest_network=False))
        self.assertIn("card", str(helpers.guest_problem(off, one_network)))
        config = documents.status_config(guest_ssid="Visitors", profiles=["default", "travel"])
        self.assertIn("Starts with", helpers.guest_state(documents.status(config=config)))
        hotspot = documents.hotspot()
        data = documents.status(hotspot=hotspot, clients=[documents.client("aa", guest=True)], config=config)
        self.assertIn("Restart", str(helpers.guest_problem(data, documents.detect())))
        self.assertIn("Not on", helpers.guest_state(data))
        hotspot["notes"].append("No guest network: the driver said no.")
        self.assertIn("the driver said no", str(helpers.guest_problem(data, None)))
        hotspot["method"] = "p2p"
        self.assertIn("hostapd method", str(helpers.guest_problem(data, None)))
        hotspot["guest"] = {"interface": "g", "ssid": "Visitors", "subnet": "10.42.42.0/24", "gateway": "10.42.42.1"}
        self.assertIsNone(helpers.guest_problem(data, documents.detect()))
        self.assertEqual(helpers.guest_state(data), "On · 1 device")
        hotspot["profile"] = "travel"
        self.assertIn("another profile", str(helpers.guest_problem(data, None)))

    def test_blocking_sites_through_the_cli(self) -> None:
        calls: List[Tuple[Callable[[backend.TwinfiBackend], backend.Result], Tuple[str, ...]]] = [
            (lambda b: b.block_sites(["a.com"], None), ("block", "a.com")),
            (lambda b: b.block_sites(["tiktok", "a.com"], "aa"), ("block", "tiktok", "a.com", "--device", "aa")),
            (lambda b: b.unblock_site("a.com", None), ("unblock", "a.com")),
            (lambda b: b.unblock_site("a.com", "aa"), ("unblock", "a.com", "--device", "aa")),
            (lambda b: b.block_ads(True), ("ads", "on")),
            (lambda b: b.block_ads(False), ("ads", "off")),
            (lambda b: b.update_ad_list(), ("ads", "update")),
        ]
        for call, args in calls:
            result = backend.Result(True, "x")
            with (
                self.subTest(args),
                mock.patch.object(backend.TwinfiBackend, "privileged", return_value=result) as run,
            ):
                call(backend.TwinfiBackend())
                self.assertEqual(run.call_args.args, ("sites", *args))
        self.assertGreater(backend.AD_LIST_TIMEOUT, adlist.DEADLINE)  # or it says it failed, and then it works

    def test_addresses_and_ports(self) -> None:
        config = documents.status_config(
            profiles=["default", "travel"],
            client_addresses={"aa": 17, "bb": 201},
            port_forwards={"8080/tcp": "aa/80", "53/udp": "aa/53", "22/tcp": "bb/22"},
        )
        hotspot = documents.hotspot(subnet="192.168.42.0/24")
        data = documents.status(hotspot=hotspot, config=config)
        ports = helpers.device_ports(data, "aa")
        assert ports is not None
        self.assertEqual((ports.fixed, ports.about), (True, "Always 192.168.42.17"))
        self.assertEqual(ports.forwards, {"8080/tcp": "Port 8080 to its port 80 (TCP)", "53/udp": "Port 53 (UDP)"})
        other = helpers.device_ports(data, "cc")
        self.assertEqual(other and (other.fixed, other.forwards), (False, {}))
        self.assertEqual(helpers.addresses_saved(data)["bb"], "Address ending in .201; Port 22 (TCP)")
        hotspot["profile"] = "travel"  # another profile's aren't in the status
        self.assertIsNone(helpers.device_ports(data, "aa"))
        self.assertEqual(helpers.addresses_saved(data), {})
        for without in (None, documents.hotspot(subnet=None)):  # off, or NetworkManager's
            self.assertIsNone(helpers.device_ports(documents.status(hotspot=without, config=config), "aa"))
        self.assertEqual(helpers.typed_port(" 080 "), "80")
        for bad in ("", "0", "65536", "http", "²"):
            with self.assertRaisesRegex(ValueError, "isn't a port"):
                helpers.typed_port(bad)

    def test_forwarding_through_the_cli(self) -> None:
        calls: List[Tuple[Callable[[backend.TwinfiBackend], backend.Result], Tuple[str, ...]]] = [
            (lambda b: b.fix_address("aa", True), ("address", "aa")),
            (lambda b: b.fix_address("aa", False), ("address", "aa", "off")),
            (lambda b: b.forward("aa", "8080", "80", False), ("forward", "aa", "8080", "80")),
            (lambda b: b.forward("aa", "53", "53", True), ("forward", "aa", "53", "53", "--udp")),
            (lambda b: b.unforward("8080/tcp"), ("unforward", "8080")),
            (lambda b: b.unforward("53/udp"), ("unforward", "53", "--udp")),
        ]
        for call, args in calls:
            result = backend.Result(True, "x")
            with (
                self.subTest(args),
                mock.patch.object(backend.TwinfiBackend, "privileged", return_value=result) as run,
            ):
                call(backend.TwinfiBackend())
                self.assertEqual(run.call_args.args, ("clients", *args))
        taken = backend.Result(True, "x", stderr="A program on this computer uses port 22 too: others reach")
        with mock.patch.object(backend.TwinfiBackend, "privileged", return_value=taken):
            self.assertIn("uses 22 too", backend.TwinfiBackend().forward("aa", "22", "22", False).message)

    def test_screen_time(self) -> None:
        for value in helpers.screen_time_options(75).values:  # as the CLI takes them
            self.assertEqual(value == "off" or helpers.screen_time_value(validate.screen_time(value)) == value, True)
        self.assertIn("1 h 15 min a day", helpers.screen_time_options(75).labels)
        self.assertEqual(helpers.screen_time_value(None), "off")
        self.assertEqual(helpers.screen_time_used(None, None), "How long it has internet each day")
        self.assertEqual(helpers.screen_time_used(60, None), "Then no internet until midnight")
        self.assertEqual(helpers.screen_time_used(60, 1500), "25 min of 1 h used today")
        self.assertEqual(helpers.screen_time_used(60, 3600), "Used up: no internet until midnight")
        config = documents.status_config(client_screen_time={"aa": 60}, client_downtime={"aa": "21:00-07:00 daily"})
        data = documents.status(hotspot=documents.hotspot(), config=config)
        for used, why in ((3600, "screen time is used up"), (60, "In its downtime")):
            client = documents.client("aa", paused=True, screen_time_seconds=used)
            self.assertIn(why, helpers.internet(data, client).text)

    def test_whether_a_device_has_internet(self) -> None:
        def of(
            paused: bool,
            running: str = "default",
            macs: Optional[List[str]] = None,
            downtime: Optional[Dict[str, str]] = None,
        ) -> Tuple[bool, str]:
            config = documents.status_config(profiles=["default", "travel"], paused_macs=macs, client_downtime=downtime)
            hotspot = documents.hotspot()
            hotspot["profile"] = running
            data = documents.status(hotspot=hotspot, config=config)
            state = helpers.internet(data, documents.client("aa", paused=paused))
            return state.paused, state.text

        self.assertEqual(of(False), (False, "It stays connected, without internet"))
        self.assertEqual(of(True, macs=["aa"]), (True, "No internet until you resume it"))
        self.assertEqual(
            of(True, downtime={"aa": "21:00-07:00 daily"}), (False, "In its downtime: no internet until 07:00")
        )
        self.assertEqual(of(True, running="travel"), (True, "No internet now"))  # why isn't known
        # Paused in the settings, but the kernel couldn't: the page mustn't claim it.
        self.assertEqual(of(False, macs=["aa"]), (True, "Paused, but it still has internet: this kernel can't stop it"))
        left = documents.status(hotspot=documents.hotspot(), config=documents.status_config(paused_macs=["aa"]))
        self.assertEqual(
            helpers.internet(left, documents.client("aa"), connected=False).text, "No internet until you resume it"
        )
        self.assertEqual([b.text for b in helpers.client_badges(documents.client("aa", paused=True))], ["No internet"])

    def test_pausing_through_the_cli(self) -> None:
        calls: List[Tuple[Callable[[backend.TwinfiBackend], backend.Result], Tuple[str, ...], str]] = [
            (lambda b: b.pause("aa"), ("pause", "aa"), "The device has no internet now."),
            (lambda b: b.resume("aa"), ("resume", "aa"), "The device has internet again."),
            (
                lambda b: b.downtime("aa", "21:00-07:00", "daily"),
                ("downtime", "aa", "21:00-07:00", "--days", "daily"),
                "Downtime set.",
            ),
            (lambda b: b.downtime("aa", "off", ""), ("downtime", "aa", "off"), "Downtime removed."),
            (lambda b: b.screen_time("aa", "2h"), ("screentime", "aa", "2h"), "Screen time set."),
            (lambda b: b.screen_time("aa", "off"), ("screentime", "aa", "off"), "Screen time removed."),
        ]
        for call, args, message in calls:
            with self.subTest(args), mock.patch.object(backend.TwinfiBackend, "privileged") as run:
                call(backend.TwinfiBackend())
                run.assert_called_once_with("clients", *args, success=message)
        still = backend.Result(True, "x", stdout="It still has downtime: no internet 21:00-07:00 daily.")
        with mock.patch.object(backend.TwinfiBackend, "privileged", return_value=still):
            self.assertIn("downtime", backend.TwinfiBackend().resume("aa").message)
        still = backend.Result(True, "x", stdout="Its screen time for today is used up: no internet until midnight.")
        with mock.patch.object(backend.TwinfiBackend, "privileged", return_value=still):
            self.assertIn("until midnight", backend.TwinfiBackend().resume("aa").message)

    def test_guest_passes(self) -> None:
        ends = "2030-01-02T18:00:00+00:00"
        config = documents.status_config(profiles=["default", "travel"], guest_passes={"aa": ends})
        self.assertEqual(helpers.guest_passes(documents.status(config=config)), {"aa": ends})
        self.assertEqual(helpers.guest_passes(documents.status()), {})
        hotspot = documents.hotspot()
        hotspot["profile"] = "travel"  # another profile's passes aren't in the status
        self.assertIsNone(helpers.guest_passes(documents.status(hotspot=hotspot, config=config)))
        when = units.moment(ends)
        badges = helpers.client_badges(documents.client("aa"), pass_ends=ends)
        self.assertEqual(badges, [helpers.Badge(f"Guest until {when}")])

    def test_guest_pass_lengths_as_the_cli_takes_them(self) -> None:
        minutes = [validate.pass_length(value) for value in helpers.PASS_LENGTHS.values]
        self.assertEqual(minutes, sorted(set(minutes)))

    def test_guest_pass_that_cant_end_says_so(self) -> None:
        for stderr, said in (
            ("", "Guest pass given."),
            ("! No watcher runs for the hotspot, so it won't follow guest_passes", "nothing watches"),
        ):
            with mock.patch.object(backend, "_run", return_value=completed(err=stderr)), self.subTest(stderr):
                self.assertIn(said, self.b.guest("aa", "3h").message)

    def test_calling_off_a_pass_that_ended_doesnt_promise_a_stay(self) -> None:
        for out, said in (("Called off the guest pass of aa", "can stay"), ("aa had no guest pass.", "already ended")):
            with mock.patch.object(backend, "_run", return_value=completed(out=out)), self.subTest(out):
                self.assertIn(said, self.b.guest("aa", "off").message)

    def test_cap_usage(self) -> None:
        phone = documents.client("aa", cap_bytes=2_000_000_000, cap_used_bytes=500_000_000)
        self.assertEqual(helpers.cap_usage(phone, "daily"), (0.25, "500 MB of 2 GB used today"))
        self.assertEqual(helpers.cap_usage(phone, "session"), (0.25, "500 MB of 2 GB used since the hotspot started"))
        self.assertEqual(helpers.cap_usage(phone, None), (0.25, "500 MB of 2 GB used"))
        phone["cap_used_bytes"] = 3_000_000_000
        self.assertEqual(helpers.cap_usage(phone, None), (1.0, "3 GB of 2 GB used"))
        phone["cap_used_bytes"] = None
        self.assertIsNone(helpers.cap_usage(phone, None))
        self.assertIsNone(helpers.cap_usage(documents.client("aa", cap_used_bytes=1), None))

    def test_device_limit_is_the_one_you_set(self) -> None:
        phone = documents.client("aa", limit_kbps=256, capped=True)  # slowed for its cap
        status = documents.status(hotspot=documents.hotspot(ssid="S"), clients=[phone])
        self.assertEqual(helpers.device_limit(status, phone), 0)
        status["config"]["client_limits"] = {"aa": 8000}
        self.assertEqual(helpers.device_limit(status, phone), 8000)
        # Another profile runs: its saved limits aren't in the status, but the limit in force is.
        status["config"]["profiles"] = ["default", "travel"]
        assert status["hotspot"] is not None
        status["hotspot"]["profile"] = "travel"
        self.assertIsNone(helpers.device_limit(status, phone))
        phone["capped"] = False
        self.assertEqual(helpers.device_limit(status, phone), 256)
        self.assertIsNone(helpers.device_limit(status, phone, connected=False))

    def test_typed_limit(self) -> None:
        for text, kbps in (("8.0", "8000"), ("12,5", "12500"), (" 0 ", "0"), ("5000", "1000000"), ("-3", "0")):
            self.assertEqual(helpers.typed_limit(text, 1.0), kbps, text)
        for text in ("", "8x", "nan", "inf"):
            self.assertEqual(helpers.typed_limit(text, 2.5), "2500", text)

    def test_device_tiles(self) -> None:
        phone = documents.client(
            "aa", download_bytes=1_234_567_890, upload_bytes=84_213_377, signal_dbm=-52, connected_seconds=1502
        )
        tiles = [("Downloaded", "1.2 GB"), ("Uploaded", "84.2 MB"), ("Signal", "Good"), ("Connected for", "25 min")]
        self.assertEqual(helpers.device_tiles(phone), tiles)
        unknown = [("Downloaded", "–"), ("Uploaded", "–"), ("Signal", "–"), ("Connected for", "–")]
        self.assertEqual(helpers.device_tiles(documents.client("aa")), unknown)

    def test_usage_in_numbers(self) -> None:
        history = {
            "2026-01-20": {"aa": 100_000_000, "bb": 50_000_000},
            "2026-01-14": {"aa": 1_000_000_000},
            "2025-12-22": {"bb": 2_000_000_000},  # 30 days, today included
            "2025-12-21": {"bb": 7_000_000_000},  # one too many
            "2026-01-21": {"bb": 1},  # the clock was put back since
        }
        today = date(2026, 1, 20)
        tiles = helpers.usage_tiles(history, today)
        self.assertEqual(
            tiles,
            [("Today", "150 MB"), ("Last 7 days", "1.1 GB"), ("Last 30 days", "3.1 GB"), ("Busiest day", "22 Dec")],
        )
        only = [("Today", "100 MB"), ("Last 7 days", "1.1 GB"), ("Last 30 days", "1.1 GB")]
        self.assertEqual(helpers.period_tiles(history, today, "aa"), only)
        self.assertEqual(helpers.period_tiles(None, today, "aa")[0], ("Today", "–"))
        self.assertEqual(helpers.period_tiles({}, today)[0], ("Today", "0 B"))
        self.assertEqual(helpers.usage_tiles({}, today)[3], ("Busiest day", "–"))
        days = helpers.daily_usage(history, today)
        self.assertEqual(
            (len(days), days[0], days[-1]), (30, (date(2025, 12, 22), 2_000_000_000), (today, 150_000_000))
        )
        self.assertEqual(days[1].used, 0)
        status = documents.status(clients=[documents.client("bb", hostname="tablet")])
        status["config"]["device_names"] = {"aa": "Mia's phone"}
        devices = helpers.usage_by_device(history, today, status)
        self.assertEqual(devices, [("tablet", "bb", 2_050_000_000), ("Mia's phone", "aa", 1_100_000_000)])
        self.assertEqual(helpers.usage_by_device({"2026-01-20": {"cc": 5}}, today, None), [("cc", "", 5)])

    def test_many_devices_are_folded(self) -> None:
        history = {"2026-01-20": {f"{i:02}": i for i in range(1, 13)}}
        devices = helpers.usage_by_device(history, date(2026, 1, 20), None)
        self.assertEqual((len(devices), devices[0].used, devices[-1]), (10, 12, ("3 other devices", "", 6)))

    def test_format_speed(self) -> None:
        for bits, text in ((0, "0 kbit/s"), (640_400, "640 kbit/s"), (12_440_000, "12.4 Mbit/s"), (2e8, "200 Mbit/s")):
            self.assertEqual(helpers.format_speed(bits), text)

    def test_speed_tracker(self) -> None:
        tracker = helpers.SpeedTracker()

        def status(started: str = "a", **counts: Tuple[int, int]) -> Status:
            clients = [documents.client(mac, download_bytes=d, upload_bytes=u) for mac, (d, u) in counts.items()]
            hotspot = documents.hotspot()
            hotspot["started_at"] = started
            return documents.status(hotspot=hotspot, clients=clients)

        tracker.add(status(aa=(1000, 500)), 0)
        self.assertEqual((tracker.samples, tracker.known), ([], True))  # one look tells no speed
        tracker.add(status(aa=(2000, 600), bb=(9000, 9000)), 5)  # what bb used before isn't of these 5 s
        self.assertEqual(tracker.samples, [(1600.0, 160.0, 0, 5)])
        tracker.add(status(aa=(3000, 600), bb=(9000, 9000)), 5.5)  # an extra look right after an action
        self.assertEqual(len(tracker.samples), 1)
        tracker.add(status(aa=(500, 0), bb=(9000, 9000)), 10)  # aa reconnected: its counters start again
        self.assertEqual(tracker.samples[-1], (800.0, 0.0, 5, 10))
        failed = status()
        failed["clients"] = [documents.client("aa")]
        for look in (None, failed):  # not known just now: the graph stays
            tracker.add(look, 12)
            self.assertEqual((len(tracker.samples), tracker.known), (2, True))
        tracker.add(status("b", aa=(5000, 0)), 15)  # another hotspot
        self.assertEqual((tracker.samples, tracker.known), ([], True))
        tracker.add(documents.status(), 20)
        self.assertEqual((tracker.samples, tracker.known), ([], False))
        tracker.add(status(), 25)  # on, without a device: whether the driver says isn't known yet
        tracker.add(status(), 30)
        tracker.add(failed, 35)  # and it doesn't
        self.assertFalse(tracker.known)
        tracker.add(status(aa=(1, 1)), 40)
        self.assertTrue(tracker.known)
        tracker.add(failed, 101)  # it stopped saying
        self.assertEqual((tracker.samples, tracker.known), ([], False))

    def total(self, used: Optional[int], action: str = "slow", period: str = "session") -> Status:
        config = documents.status_config(total_cap=5000, total_cap_action=action, data_cap_period=period)
        return documents.status(
            hotspot=documents.hotspot(), config=config, total_cap_bytes=5_000_000_000, total_cap_used_bytes=used
        )

    def test_total_cap_usage(self) -> None:
        self.assertIsNone(helpers.total_cap_usage(documents.status(hotspot=documents.hotspot())))
        self.assertIsNone(helpers.total_cap_usage(self.total(None)))
        use = helpers.total_cap_usage(self.total(1_000_000_000))
        assert use is not None
        self.assertEqual(
            use, (0.2, "1 GB of 5 GB used since the hotspot started. When it's used up, all devices are slowed")
        )
        use = helpers.total_cap_usage(self.total(6_000_000_000, "stop", "daily"))
        assert use is not None
        self.assertEqual(use, (1.0, "6 GB of 5 GB used today. The hotspot stops"))
        other = self.total(1_000_000_000)  # another profile runs: what comes then isn't known
        assert other["hotspot"] is not None
        other["config"]["profiles"], other["hotspot"]["profile"] = ["default", "travel"], "travel"
        self.assertEqual((helpers.total_cap_usage(other) or ("", ""))[1], "1 GB of 5 GB used")

    def test_devices_slowed_for_the_total_cap_did_not_use_theirs(self) -> None:
        caps = helpers.CapTracker()
        caps.capped(self.total(0))
        used_up = self.total(5_000_000_000)
        assert used_up["hotspot"] is not None
        used_up["hotspot"]["capped"] = ["aa", "bb"]
        self.assertEqual(caps.capped(used_up), [])

    def test_total_cap_news(self) -> None:
        tracker = helpers.TotalCapTracker()
        self.assertIsNone(tracker.news(self.total(3_900_000_000)))
        self.assertEqual(
            tracker.news(self.total(4_100_000_000)),
            "82% of the hotspot's data cap is used. When all of it is, all devices are slowed.",
        )
        self.assertIsNone(tracker.news(self.total(4_200_000_000)))  # said already
        self.assertIsNone(tracker.news(None))  # the status couldn't be read
        self.assertEqual(
            tracker.news(self.total(5_000_000_000)), "The hotspot's data cap is used up. All devices are slowed."
        )
        self.assertIsNone(tracker.news(self.total(5_100_000_000)))
        other = self.total(4_100_000_000)  # another profile runs: what comes then isn't known
        assert other["hotspot"] is not None
        other["config"]["profiles"], other["hotspot"]["profile"] = ["default", "travel"], "travel"
        fresh = helpers.TotalCapTracker()
        fresh.news(self.total(0))
        self.assertEqual(fresh.news(other), "82% of the hotspot's data cap is used.")
        self.assertIsNone(tracker.news(self.total(0)))  # midnight: it starts again
        self.assertIn("the hotspot stops", tracker.news(self.total(4_000_000_000, "stop")) or "")
        tracker.news(documents.status())
        # The app opens on a hotspot that is past it: the Hotspot tab shows that, it isn't news.
        self.assertIsNone(tracker.news(self.total(4_500_000_000)))

    def test_speed_of_each_device(self) -> None:
        tracker = helpers.SpeedTracker()

        def look(now: float, **counts: Tuple[int, int]) -> None:
            clients = [documents.client(mac, download_bytes=d, upload_bytes=u) for mac, (d, u) in counts.items()]
            tracker.add(documents.status(hotspot=documents.hotspot(), clients=clients), now)

        look(0, aa=(0, 0), bb=(0, 0))
        self.assertEqual(tracker.devices, {})
        look(5, aa=(10_000_000, 1_000_000), bb=(100, 0), cc=(5, 5))  # cc just joined: not known yet
        self.assertEqual({mac: s.download for mac, s in tracker.devices.items()}, {"aa": 16e6, "bb": 160.0})
        self.assertEqual(helpers.device_speed(tracker.devices["aa"]), "Now ↓ 16.0 Mbit/s ↑ 1.6 Mbit/s")
        self.assertEqual(helpers.device_speed(tracker.devices["bb"]), "Not using data now")
        self.assertEqual(helpers.device_speed(None), "")
        self.assertEqual(helpers.busiest_device(tracker.devices), "aa")
        look(200, aa=(10_000_000, 1_000_000))  # suspended: an average over it says nothing about now
        self.assertEqual(tracker.devices, {})
        tracker.add(documents.status(), 205)
        self.assertEqual(tracker.devices, {})

    def test_busiest_device_slows_the_others(self) -> None:
        def speeds(**mbps: float) -> Dict[str, helpers.Speed]:
            return {mac: helpers.Speed(value * 1e6, 0, 0, 5) for mac, value in mbps.items()}

        for devices, busiest in (
            (speeds(aa=20), None),  # nobody else to slow down
            (speeds(aa=20, bb=1), "aa"),
            (speeds(aa=5, bb=5, cc=5), None),  # they share it
            (speeds(aa=0.5, bb=0), None),  # next to nothing
            ({}, None),
        ):
            with self.subTest(devices):
                self.assertEqual(helpers.busiest_device(devices), busiest)

    def test_graphs_in_words(self) -> None:
        """What a screen reader says for them."""
        self.assertEqual(helpers.speed_summary([None, None]), "Speed over the last 5 minutes: measuring")
        bars = [None, helpers.Speed(9e6, 1e6, 0, 5), helpers.Speed(2e6, 5e5, 5, 10)]
        self.assertEqual(
            helpers.speed_summary(bars),
            "Speed over the last 5 minutes: now download 2.0 Mbit/s, upload 500 kbit/s; peak 10.0 Mbit/s together",
        )
        today = date(2026, 1, 20)
        history = {"2026-01-20": {"aa": 2_000_000}, "2026-01-17": {"aa": 5_000_000_000}}
        self.assertEqual(
            helpers.usage_summary(helpers.daily_usage(history, today)),
            "Data used each day in the last 30 days: today 2.0 MB; most on Sat 17 Jan, 5.0 GB; 5.0 GB in all",
        )
        self.assertIn("today 0 B", helpers.usage_summary(helpers.daily_usage({}, today)))

    def test_shortcuts_are_unique_and_shown(self) -> None:
        accels = [accel for shortcut in helpers.SHORTCUTS for accel in shortcut.accels]
        self.assertEqual(len(accels), len(set(accels)))
        shown = ElementTree.fromstring(helpers.shortcuts_ui())
        titles = [p.text for p in shown.iter("property") if p.get("name") == "title"]
        for shortcut in helpers.SHORTCUTS:
            self.assertIn(shortcut.title, titles)

    def test_speed_bars_stand_at_their_time(self) -> None:
        tracker = helpers.SpeedTracker()
        self.assertEqual(set(tracker.bars()), {None})
        phone = documents.client("aa", download_bytes=0, upload_bytes=0)
        look = documents.status(hotspot=documents.hotspot(), clients=[phone])

        def add(now: float, megabytes: int) -> None:
            phone["download_bytes"] = (phone["download_bytes"] or 0) + megabytes * 1_000_000
            tracker.add(look, now)

        def shown() -> List[Optional[int]]:
            return [round(speed.download / 1e6) if speed else None for speed in tracker.bars()]

        add(1000, 0)
        add(1005.2, 13)  # polls aren't exactly 5 s apart
        add(1010.1, 0)
        self.assertEqual(shown()[-3:], [None, 20, 0])
        add(1025.1, 15)  # only every 15 s while the window is hidden: three bars
        self.assertEqual(shown()[-6:], [None, 20, 0, 8, 8, 8])
        add(1225.1, 500)  # suspended for 200 s: a gap
        add(1230.1, 5)
        self.assertEqual(shown()[-46:], [20, 0, 8, 8, 8, *[None] * 40, 8])
        self.assertEqual(len(shown()), helpers.SPEED_BARS)
        add(1290.1, 0)
        add(1326.1, 0)
        self.assertNotIn(20, shown())  # more than 5 minutes ago
        self.assertEqual(len(tracker.samples), 3)

    def test_client_address(self) -> None:
        self.assertEqual(helpers.client_address(documents.client("aa", ip="10.0.0.2")), "10.0.0.2 · aa")
        self.assertEqual(helpers.client_address(documents.client("aa")), "no address yet · aa")

    def test_device_icon_from_its_name(self) -> None:
        for name, icon in (
            ("pixel-8", "phone-symbolic"),
            ("Mias-iPhone", "phone-symbolic"),
            ("Galaxy-Tab-S9", "tablet-symbolic"),
            ("iPad", "tablet-symbolic"),
            ("DESKTOP-4F2K", "computer-symbolic"),
            ("Karans-MacBook-Pro", "computer-symbolic"),
            ("LG-webOS-TV", "video-display-symbolic"),
            ("PS5-123", "input-gaming-symbolic"),
            ("EPSON-printer", "printer-symbolic"),
            ("stvincent", "network-wireless-symbolic"),  # "tv" inside a word says nothing
            ("", "network-wireless-symbolic"),
        ):
            with self.subTest(name):
                self.assertEqual(helpers.device_icon(documents.client("aa", hostname=name)), icon)
        named = documents.client("aa", hostname="android-3f2a", name="Living room TV")
        self.assertEqual(helpers.device_icon(named), "video-display-symbolic")  # your name for it says more

    def test_signal_icon(self) -> None:
        self.assertEqual(helpers.signal_icon(-52), "network-wireless-signal-excellent-symbolic")
        self.assertEqual(helpers.signal_icon(-65), "network-wireless-signal-ok-symbolic")
        self.assertEqual(helpers.signal_icon(-80), "network-wireless-signal-weak-symbolic")
        self.assertEqual(helpers.signal_icon(None), "")

    def test_status_card(self) -> None:
        self.assertEqual(helpers.status_card(None).badge.text, "Unavailable")
        off = helpers.status_card(documents.status())
        self.assertEqual((off.title, off.badge), ("Hotspot is off", helpers.Badge("Off")))
        hotspot = documents.hotspot(ssid="Home")
        on = helpers.status_card(documents.status(hotspot=hotspot))
        self.assertEqual((on.title, on.badge), ("Home", helpers.Badge("On", "success")))
        self.assertEqual(on.subtitle, "")
        stops = helpers.status_card(documents.status(hotspot=hotspot, idle_stop_at="2026-01-02T10:30:00+00:00"))
        self.assertRegex(stops.subtitle, r"^Stops at \d\d:\d\d unless a device connects$")
        self.assertEqual(helpers.status_card(documents.status(), "Starting…").badge.text, "Starting…")

    def test_stat_tiles(self) -> None:
        self.assertEqual(helpers.stat_tiles(documents.status(), datetime.now(timezone.utc)), [])
        hotspot = documents.hotspot()
        hotspot["started_at"] = "2026-01-02T10:00:00+00:00"
        status = documents.status(hotspot=hotspot, clients=[documents.client("aa")], data_used_bytes=1_200_000_000)
        now = datetime(2026, 1, 2, 13, 5, tzinfo=timezone.utc)
        self.assertEqual(
            [tuple(tile) for tile in helpers.stat_tiles(status, now)],
            [("Devices", "1"), ("Data used", "1.2 GB"), ("Running for", "3 h 5 min"), ("Band", "2.4 GHz")],
        )
        hotspot["started_at"] = "nonsense"
        status["data_used_bytes"] = None
        values = {tile.label: tile.value for tile in helpers.stat_tiles(status, now)}
        self.assertEqual((values["Running for"], values["Data used"]), ("–", "–"))
        hotspot["started_at"] = "2026-01-02T14:00:00+00:00"  # the clock was put back
        self.assertEqual(helpers.stat_tiles(status, now)[2].value, "0 s")

    def test_a_cap_nothing_follows_says_so(self) -> None:
        """From the CLI's own warnings, which know whether this hotspot is watched."""

        def cap(systemd: bool, watched: bool) -> str:
            err = io.StringIO()
            guard = SimpleNamespace(available=lambda: systemd, active=lambda: watched, service_watches=lambda: False)
            hotspot = SimpleNamespace(current=lambda: object())
            with mock.patch.multiple(config_cmd, guard=guard, hotspot=hotspot), contextlib.redirect_stderr(err):
                config_cmd.warn_unwatched(["client_caps"])
            with mock.patch("twinfi_gui.backend._run", return_value=completed(err=err.getvalue())):
                return self.b.cap("aa", "500").message

        self.assertEqual(cap(systemd=True, watched=True), "Data cap set.")
        self.assertIn("nothing watches this hotspot", cap(systemd=True, watched=False))
        self.assertIn("Start at boot", cap(systemd=False, watched=False))

    def test_start_with_a_new_name_and_password(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.b.start(ssid="-Café", password="secret123")
        self.assertEqual(run.call_args[0][0][2:], ["start", "--ssid=-Café", "--password-stdin"])
        self.assertEqual(run.call_args.kwargs["input"], "secret123\n")  # never on the command line

    def test_start_waits_longer_than_other_actions(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.b.start()
            self.assertEqual(run.call_args.kwargs["timeout"], 180)
            self.b.stop()
            self.assertEqual(run.call_args.kwargs["timeout"], 120)
            self.b.restart()
            self.assertEqual(run.call_args.kwargs["timeout"], 240)

    def test_pkexec_failures(self) -> None:
        cases = [
            (completed(126), "Authentication cancelled."),
            (completed(127, err="Error executing command as another user: Not authorized"), "Not authorized."),
            (completed(127, err="==== AUTHENTICATION FAILED ===\nNo authentication agent found."), "No polkit"),
            (completed(1, err="  ✘  Could not start the hotspot.\n     hint"), "Could not start the hotspot."),
            (completed(1, err="  ⚠  Cleaned up.\n     hint\n  ✘  No Wi-Fi card.\n"), "No Wi-Fi card."),
            (completed(3, out="", err=""), "Unknown error"),
        ]
        for proc, message in cases:
            with mock.patch.object(subprocess, "run", return_value=proc):
                self.assertTrue(self.b.stop().message.startswith(message), (proc, self.b.stop().message))
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError):
            self.assertIn("pkexec", self.b.stop().message)
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertIn("timed out", self.b.stop().message)
        with mock.patch.object(subprocess, "run", side_effect=PermissionError(1, "Operation not permitted")):
            self.assertEqual(self.b.stop().message, "Could not run twinfi: Operation not permitted")

    def test_says_when_a_saved_change_waits_for_a_restart(self) -> None:
        later = subprocess.CompletedProcess([], 0, "  →  Restart the hotspot to apply: sudo twinfi stop\n", "")
        with mock.patch.object(subprocess, "run", return_value=later):
            self.assertEqual(
                self.b.set_config({"band": "a"}).message, "Settings saved. Restart the hotspot to use them."
            )
            self.assertEqual(self.b.use_profile("travel").message, "Using profile “travel” from the next start.")
            self.assertEqual(self.b.generate_password().message, "New password set. Restart the hotspot to use it.")
            for result in (self.b.set_config({"band": "a"}), self.b.use_profile("t"), self.b.generate_password()):
                self.assertTrue(result.restart)  # the window offers to do it
        now = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(subprocess, "run", return_value=now):
            self.assertEqual(self.b.set_config({"band": "a"}).message, "Settings saved.")
            self.assertEqual(self.b.generate_password().message, "New password set.")
            self.assertFalse(self.b.set_config({"band": "a"}).restart)
        now = subprocess.CompletedProcess(
            [], 0, "  →  Applied. Devices need the new name or password to join it.\n", ""
        )
        with mock.patch.object(subprocess, "run", return_value=now):
            self.assertIn("Devices need the new name", self.b.set_config({"ssid": "a"}).message)
            self.assertEqual(self.b.generate_password().message, "New password set. Devices need it to join.")

    def test_secrets(self) -> None:
        payload = documents.config_json(documents.status_config(), password="p4ssword")
        newer = {**payload, "added_later": 1}
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(newer))) as run:
            result = self.b.secrets()
        self.assertEqual(result.config, newer)
        self.assertEqual(run.call_args[0][0][2:], ["config", "--json", "--show-password"])
        partial = {"settings": {"ssid": "S"}, "password": "p4ssword"}
        for out in ("not json", "[1]", json.dumps(partial)):
            with mock.patch.object(subprocess, "run", return_value=completed(out=out)):
                self.assertFalse(self.b.secrets().ok)

    def test_people_commands(self) -> None:
        join = {"ssid": "S", "password": "p4ssword", "hidden": False}
        waits = "Restart the hotspot to apply: sudo twinfi restart"
        for act, argv in (
            (self.b.add_person, ["people", "add", "--json", "--", "-Ana"]),
            (self.b.show_person, ["people", "show", "--json", "--", "-Ana"]),
        ):
            out = json.dumps({"join": join, "problem": None})
            with self.subTest(argv), mock.patch.object(subprocess, "run", return_value=completed(out=out)) as run:
                result = act("-Ana")
                self.assertEqual((result.ok, result.join, result.restart), (True, join, False))
                self.assertEqual(run.call_args[0][0][2:], argv)
        with mock.patch.object(
            subprocess, "run", return_value=completed(out=json.dumps({"join": join, "problem": waits}))
        ):
            result = self.b.add_person("Ana")
        self.assertTrue(result.restart)
        self.assertIn("once the hotspot is restarted", result.message)
        needs = json.dumps({"join": join, "problem": "It needs hostapd."})
        with mock.patch.object(subprocess, "run", return_value=completed(out=needs)):
            self.assertEqual(self.b.add_person("Ana").message, "It needs hostapd.")
        for out in ("no", '{"join": 1}'):
            with mock.patch.object(subprocess, "run", return_value=completed(out=out)):
                self.assertFalse(self.b.show_person("Ana").ok)
        with mock.patch.object(subprocess, "run", return_value=completed(1, err="no")):
            self.assertEqual(self.b.show_person("Ana").message, "no")
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            self.assertTrue(self.b.remove_person("Ana").ok)
        self.assertEqual(run.call_args[0][0][2:], ["people", "remove", "--", "Ana"])

    def test_group_commands(self) -> None:
        mac = "aa:00:00:00:00:01"
        cases: List[Tuple[Callable[[], backend.Result], List[str]]] = [
            (lambda: self.b.create_group("-Kids"), ["add", "--", "-Kids"]),
            (lambda: self.b.delete_group("Kids"), ["remove", "--", "Kids"]),
            (lambda: self.b.add_to_group("Kids", mac), ["add", "--", "Kids", mac]),
            (lambda: self.b.remove_from_group("Kids", mac), ["remove", "--", "Kids", mac]),
            (lambda: self.b.pause_group("Kids"), ["pause", "--", "Kids"]),
            (lambda: self.b.resume_group("Kids"), ["resume", "--", "Kids"]),
            (lambda: self.b.group_screen_time("Kids", "90m"), ["screentime", "--", "Kids", "90m"]),
            (lambda: self.b.group_downtime("Kids", "off", ""), ["downtime", "--", "Kids", "off"]),
            (lambda: self.b.block_group_sites("Kids", ["tiktok", "a.com"]), ["block", "--", "Kids", "tiktok", "a.com"]),
            (lambda: self.b.unblock_group_site("Kids", "a.com"), ["unblock", "--", "Kids", "a.com"]),
        ]
        for work, args in cases:
            with self.subTest(args), mock.patch.object(subprocess, "run", return_value=completed()) as run:
                self.assertTrue(work().ok)
                self.assertEqual(run.call_args[0][0][2:], ["groups", *args])

    def test_backup_commands(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed(out="{}")) as run:
            self.assertEqual(self.b.make_backup().stdout, "{}")
            self.assertEqual(run.call_args[0][0][2:], ["backup", "-"])
            self.assertEqual(self.b.restore_backup("{}").message, "Settings restored.")
            self.assertEqual((run.call_args[0][0][2:], run.call_args[1]["input"]), (["restore", "-"], "{}"))
            self.b.undo_restore()
            self.assertEqual(run.call_args[0][0][2:], ["restore", "--undo"])
        waits = completed(
            out="Restart the hotspot to apply: sudo twinfi restart",
            err="  ⚠  Profile 'a' was for w.\nother\n  ⚠  No schedule.\n",
        )
        with mock.patch.object(subprocess, "run", return_value=waits):
            result = self.b.restore_backup("{}")
        self.assertTrue(result.restart)
        self.assertEqual(
            result.message, "Settings restored. Restart the hotspot to use them. Profile 'a' was for w. No schedule."
        )
        with mock.patch.object(subprocess, "run", return_value=completed(2, err="✘ That isn't a twinfi backup.")):
            self.assertEqual(self.b.restore_backup("x").message, "That isn't a twinfi backup.")

    def test_problem_report(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed(out="all of it")) as run:
            self.assertEqual(self.b.make_report().stdout, "all of it")
            self.assertEqual(run.call_args[0][0][2:], ["report", "-"])
        self.assertEqual(
            helpers.new_issue_url("0.16.0"),
            "https://github.com/krotrn/twinfi/issues/new?template=bug_report.yml&version=twinfi+0.16.0",
        )

    @unittest.skipUnless(ISSUE_FORM.exists(), "packages are built without .github")
    def test_the_issue_form_has_the_field_the_address_fills_in(self) -> None:
        self.assertIn("id: version", ISSUE_FORM.read_text())

    def test_phone_commands(self) -> None:
        mac = "aa:bb:cc:dd:ee:ff"
        now = {"on": True, "devices": [mac], "address": None, "fingerprint": None, "problem": None, "password": "pw"}
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(now))) as run:
            self.assertEqual(self.b.phones(), now)
            self.assertEqual(run.call_args[0][0][1:], ["phone", "show", "--json"])
            changes: List[Tuple[Callable[[], backend.Result], List[str]]] = [
                (lambda: self.b.allow_phone(mac), ["phone", "on", "--json", "--", mac]),
                (self.b.turn_on_phones, ["phone", "on", "--json"]),
                (self.b.new_phone_password, ["phone", "password", "--json"]),
            ]
            for work, args in changes:
                result = work()
                self.assertEqual((result.ok, result.phones), (True, now))
                self.assertEqual(run.call_args[0][0][2:], args)
            self.assertTrue(self.b.turn_off_phones().ok)
            self.assertEqual(run.call_args[0][0][2:], ["phone", "off"])
            self.assertTrue(self.b.forbid_phone(mac).ok)
            self.assertEqual(run.call_args[0][0][2:], ["phone", "remove", mac])
        with mock.patch.object(subprocess, "run", return_value=completed(out="{}")):
            self.assertIsNone(self.b.phones())
            self.assertFalse(self.b.turn_on_phones().ok)

    def test_which_phones_can_be_allowed(self) -> None:
        phone, tv = "aa:00:00:00:00:01", "aa:00:00:00:00:02"
        config = documents.status_config(device_names={tv: "TV"})
        data = documents.status(config=config, clients=[documents.client(mac=phone, hostname="Pixel")])
        for allowed, offered in (([], ["Choose one", "Pixel", "TV"]), ([phone], ["Choose one", "TV"])):
            options = helpers.phone_options(data, allowed)
            self.assertEqual(options.labels if options else None, offered)
        self.assertIsNone(helpers.phone_options(data, [phone, tv]))

    def test_vpn_commands(self) -> None:
        calls: Tuple[Tuple[Callable[[], backend.Result], List[str]], ...] = (
            (lambda: self.b.turn_on_vpn("wg0", None), ["on", "--all", "--", "wg0"]),
            (lambda: self.b.turn_on_vpn("wg0", ["aa", "bb"]), ["on", "--only", "aa", "bb", "--", "wg0"]),
            (self.b.turn_off_vpn, ["off"]),
            (lambda: self.b.send_only_through_vpn("aa"), ["on", "--only", "aa"]),
            (self.b.send_all_through_vpn, ["on", "--all"]),
            (lambda: self.b.add_to_vpn("aa"), ["add", "aa"]),
            (lambda: self.b.remove_from_vpn("aa"), ["remove", "aa"]),
            (lambda: self.b.disconnect_vpn("home"), ["disconnect", "home"]),
            (lambda: self.b.delete_vpn("home"), ["delete", "home"]),
        )
        for call, args in calls:
            answer = completed(err="  ⚠  They have no internet now.\n")
            with self.subTest(args), mock.patch.object(subprocess, "run", return_value=answer) as run:
                self.assertIn("no internet now", call().message)
                self.assertEqual(run.call_args[0][0][2:], ["vpn", *args])

    def test_adding_a_vpn(self) -> None:
        for out, said in (
            ("  ✔  Added the VPN home, and connected it\n", "home is added and connected."),
            ("", "home is added."),
        ):
            answer = completed(out=out, err="  ⚠  It isn't connected yet.\n")
            with self.subTest(said), mock.patch.object(backend, "_run_heard", return_value=answer) as run:
                result = self.b.import_vpn("home", "client\nsecret", print)
                self.assertEqual(result.message, f"{said} It isn't connected yet.")
                self.assertEqual(run.call_args[0][0][2:], ["vpn", "import", "-", "--log", "--name", "home"])
                self.assertEqual(run.call_args[0][1], "client\nsecret")

    def test_connecting_a_vpn(self) -> None:
        answer = completed(err="  ⚠  The server didn't answer yet.\n")
        with mock.patch.object(backend, "_run_heard", return_value=answer) as run:
            result = self.b.connect_vpn("home", print)
        self.assertEqual(result.message, "home is connected. The server didn't answer yet.")
        self.assertEqual(run.call_args[0][0], ["pkexec", self.b.twinfi, "vpn", "connect", "--log", "home"])

    def test_what_a_vpn_lacks_is_said(self) -> None:
        said = "  ⚠  Left out: x\n  ✘  It can't.\n     Install the plugin: network-manager-openvpn\n     Then: sudo twinfi vpn on\n"
        with mock.patch.object(backend, "_run_heard", return_value=completed(1, err=said)):
            for result in (self.b.import_vpn("a", "", print), self.b.connect_vpn("a", print)):
                self.assertEqual(result.message, "It can't. Install the plugin: network-manager-openvpn")

    def test_guest_network_commands(self) -> None:
        join = {"ssid": "S", "password": "p4ssword", "hidden": False}
        out = json.dumps({"join": join, "problem": None})
        with mock.patch.object(subprocess, "run", return_value=completed(out=out)) as run:
            self.assertEqual(self.b.turn_on_guest("-S", "p4ssword").join, join)
            self.assertEqual(run.call_args[0][0][2:], ["guest", "on", "--json", "--password-stdin", "--", "-S"])
            self.assertEqual(run.call_args[1]["input"], "p4ssword\n")
            self.b.turn_on_guest("", "")
            self.assertEqual(run.call_args[0][0][2:], ["guest", "on", "--json"])
            self.assertEqual(self.b.show_guest().join, join)
            self.assertTrue(self.b.turn_off_guest().ok)
            self.assertEqual(run.call_args[0][0][2:], ["guest", "off"])
        needs = json.dumps({"join": join, "problem": "It needs hostapd."})
        with mock.patch.object(subprocess, "run", return_value=completed(out=needs)):
            self.assertEqual(self.b.turn_on_guest("", "").message, "It needs hostapd.")

    def test_unprivileged_reads(self) -> None:
        status, detect = documents.status(), documents.detect()
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(status))):
            self.assertEqual(self.b.status(), status)
            self.assertIsNone(self.b.detect())  # a status document isn't a detect one
        days = {"2026-01-20": {"aa:bb:cc:dd:ee:ff": 2100000}}
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(days))):
            self.assertEqual(self.b.usage(), days)
        with mock.patch.object(subprocess, "run", return_value=completed(out="date,device,mac,bytes\n")) as run:
            self.assertEqual(self.b.usage_csv(), "date,device,mac,bytes\n")
            self.assertEqual(run.call_args[0][0][1:], ["usage", "--csv"])
        for failed_run in ({"return_value": completed(1)}, {"side_effect": OSError("nope")}):
            with mock.patch.object(subprocess, "run", **failed_run):
                self.assertIsNone(self.b.usage_csv())
        with mock.patch.object(subprocess, "run", return_value=completed(out='{"2026-01-20": 5}')):
            self.assertIsNone(self.b.usage())
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(detect))):
            self.assertEqual(self.b.detect(), detect)
        wrong = {**status, "active": "yes"}
        for failed in (completed(1), completed(out="[]"), completed(out="{}"), completed(out="nope")) + (
            completed(out=json.dumps({"active": True})),
            completed(out=json.dumps(wrong)),
        ):
            with mock.patch.object(subprocess, "run", return_value=failed):
                self.assertIsNone(self.b.status())
        with mock.patch.object(subprocess, "run", return_value=completed(out="\x1b[1mhi\x1b[0m")):
            self.assertEqual(self.b.text("detect"), "hi")
        with mock.patch.object(subprocess, "run", side_effect=OSError("nope")):
            self.assertEqual(self.b.text("detect"), "nope")
            self.assertIsNone(self.b.status())

    def test_everyday_actions_without_a_password(self) -> None:
        """Only once the user turned that on, only those, and only where the program for them is."""
        with tempfile.TemporaryDirectory() as tmp:
            twinfi, everyday = Path(tmp) / "twinfi", Path(tmp) / "twinfi-everyday"
            b = backend.TwinfiBackend(str(twinfi))

            def program(act: Callable[[], object], without_asking: bool) -> str:
                status = json.dumps(documents.status(without_asking=without_asking))
                with mock.patch.object(subprocess, "run", return_value=completed(out=status)) as run:
                    b.status()
                    act()
                    return str(run.call_args[0][0][1])

            self.assertEqual(program(b.stop, True), str(twinfi))  # an older install: no such program
            everyday.touch(0o755)
            self.assertEqual(program(b.stop, True), str(everyday))
            self.assertEqual(program(lambda: b.pause("tv"), True), str(everyday))
            self.assertEqual(program(lambda: b.rename("aa:bb:cc:dd:ee:ff", "-Mia"), True), str(everyday))
            self.assertEqual(program(b.turn_off_vpn, True), str(everyday))
            for asks in (b.secrets, b.generate_password, b.make_backup, lambda: b.start(ssid="New")):
                self.assertEqual(program(asks, True), str(twinfi))
            self.assertEqual(program(b.stop, False), str(twinfi))

    def test_command_shapes(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=completed()) as run:
            commands: List[Tuple[Callable[[], backend.Result], List[str]]] = [
                (lambda: self.b.use_profile("travel"), ["profile", "use", "travel"]),
                (lambda: self.b.create_profile("t2"), ["profile", "create", "t2"]),
                (lambda: self.b.delete_profile("t2"), ["profile", "delete", "t2"]),
                (lambda: self.b.generate_password(), ["config", "--generate-password"]),
                (lambda: self.b.disconnect("phone", block=True), ["clients", "disconnect", "phone", "--block"]),
                (lambda: self.b.unblock("aa"), ["clients", "unblock", "aa"]),
                (lambda: self.b.limit("phone", 100), ["clients", "limit", "phone", "100"]),
                (lambda: self.b.unlimit("phone"), ["clients", "unlimit", "phone"]),
                (lambda: self.b.cap("aa", "500"), ["clients", "cap", "aa", "500"]),
                (lambda: self.b.cap("aa", "off"), ["clients", "cap", "aa", "off"]),
                (lambda: self.b.cap("aa", ""), ["clients", "uncap", "aa"]),
                (lambda: self.b.guest("aa", "3h"), ["clients", "guest", "aa", "3h"]),
                (lambda: self.b.guest("aa", "off"), ["clients", "guest", "aa", "off"]),
                (lambda: self.b.rename("aa", "-Mia"), ["clients", "name", "--", "aa", "-Mia"]),
                (lambda: self.b.rename("aa", ""), ["clients", "name", "--", "aa"]),
                (lambda: self.b.set_autostart(True), ["enable"]),
                (lambda: self.b.set_autostart(False), ["disable"]),
                (lambda: self.b.set_no_password(True), ["no-password", "on"]),
                (lambda: self.b.set_no_password(False), ["no-password", "off"]),
                (lambda: self.b.stop(), ["stop"]),
                (lambda: self.b.restart(), ["restart"]),
                (
                    lambda: self.b.set_schedule("22:00-06:00", "mon-fri"),
                    ["schedule", "22:00-06:00", "--days", "mon-fri"],
                ),
                (lambda: self.b.remove_schedule(), ["schedule", "off"]),
                (
                    lambda: self.b.set_config({"band": "a", "channel": "auto"}),
                    ["config", "--set", "band=a", "--set", "channel=auto"],
                ),
            ]
            for call, tail in commands:
                call()
                self.assertEqual(run.call_args[0][0][2:], tail)
        self.assertFalse(backend.TwinfiBackend("/nonexistent/twinfi").available())


# libadwaita 1.0 / GTK 4.6 is the floor (Ubuntu & Pop!_OS 22.04, Linux Mint 21).
BASELINE_ADW = {
    "ActionRow",
    "Application",
    "ApplicationWindow",
    "Clamp",
    "ComboRow",
    "ExpanderRow",
    "HeaderBar",
    "PreferencesGroup",
    "PreferencesPage",
    "PreferencesRow",
    "StatusPage",
    "Toast",
    "ToastOverlay",
    "ToastPriority",
    "ViewStack",
    "ViewSwitcher",
    "ViewSwitcherPolicy",
    "Window",
    "get_major_version",
    "get_minor_version",
}
NEWER_METHODS = (
    "add_titled_with_icon",  # Adw 1.2
    "set_header_suffix",  # Adw 1.1
    "set_subtitle_selectable",  # Adw 1.3
    "AlertDialog",
    "MessageDialog",
    "SwitchRow",
    "SpinRow",
    "ToolbarView",
    "Banner",
    "Breakpoint",
    "NavigationView",
    "OverlaySplitView",
    "Spinner",  # Adw 1.2+ widgets
)


class PortabilityTests(unittest.TestCase):
    def sources(self) -> Dict[Path, str]:
        return {p: p.read_text() for p in GUI_DIR.rglob("*.py") if p.name != "compat.py"}

    def test_only_baseline_libadwaita_widgets(self) -> None:
        for path, text in self.sources().items():
            used = set(re.findall(r"\bAdw\.(\w+)", text))
            self.assertLessEqual(used, BASELINE_ADW, f"{path.name} uses {used - BASELINE_ADW}; go through compat.py")

    def test_no_newer_apis(self) -> None:
        for path, text in self.sources().items():
            for name in NEWER_METHODS:
                needle = f"Adw.{name}" if name[0].isupper() else f".{name}("
                self.assertFalse(needle in text, f"{path.name} uses {needle}; go through compat.py")

    def test_import_time_code_uses_only_baseline_libadwaita(self) -> None:
        """Names newer than libadwaita 1.1 may appear only where they run on demand.

        Code that runs while a module is imported (module and class bodies,
        decorators, defaults; not annotations, which aren't evaluated) crashes
        the app on Ubuntu 22.04 if it touches e.g. ``Adw.SwitchRow``.
        """
        allowed = BASELINE_ADW | {"get_major_version", "get_minor_version"}
        for path in GUI_DIR.rglob("*.py"):
            used = {
                node.attr
                for node in import_time_nodes(ast.parse(path.read_text()))
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "Adw"
            }
            self.assertLessEqual(used, allowed, f"{path.name} uses {used - allowed} at import")

    def test_desktop_file_matches_app_id(self) -> None:
        desktop = (GUI_DIR / "data" / f"{helpers.APP_ID}.desktop").read_text()
        self.assertIn(f"StartupWMClass={helpers.APP_ID}", desktop)

    def test_metainfo_matches_app_id_and_version(self) -> None:
        import xml.etree.ElementTree as ET

        root = ET.parse(GUI_DIR / "data" / f"{helpers.APP_ID}.metainfo.xml").getroot()
        self.assertEqual(root.findtext("id"), helpers.APP_ID)
        self.assertEqual(root.findtext("launchable"), f"{helpers.APP_ID}.desktop")
        release = root.find("releases/release")
        assert release is not None
        self.assertEqual(release.get("version"), __version__)


def import_time_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    """Every AST node evaluated when the module is imported (annotations excluded)."""
    pending: List[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(node.decorator_list)
            pending.extend(d for d in node.args.defaults + node.args.kw_defaults if d is not None)
            continue
        if isinstance(node, ast.ClassDef):
            pending.extend(node.decorator_list)
            pending.extend(node.bases)
            pending.extend(node.body)
            continue
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                pending.append(node.value)
            continue
        if isinstance(node, ast.Lambda):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def load_tray(module: str = "item") -> types.ModuleType:
    """A module of twinfi_gui.tray, with a stand-in for PyGObject where it isn't installed."""
    try:
        import gi  # noqa: F401
    except ImportError:
        pass
    else:
        return importlib.import_module(f"twinfi_gui.tray.{module}")

    class Variant:
        def __init__(self, fmt: str, value: object) -> None:
            self.fmt, self.value = fmt, value

        def unpack(self) -> object:
            return self.value

    glib = types.SimpleNamespace(
        Variant=Variant, Error=type("Error", (Exception,), {}), idle_add=lambda function: function()
    )
    gio = types.SimpleNamespace(bus_get_sync=lambda *_: None, BusType=types.SimpleNamespace(SESSION=0))
    gi = types.ModuleType("gi")
    repository = types.ModuleType("gi.repository")
    vars(repository).update(GLib=glib, Gio=gio)
    vars(gi).update(repository=repository)
    with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}):
        for name in [name for name in sys.modules if name.startswith("twinfi_gui.tray")]:
            del sys.modules[name]
        return importlib.import_module(f"twinfi_gui.tray.{module}")


def plain(value: object) -> object:
    """``value`` with every variant in it unpacked, at any depth."""
    unpack = getattr(value, "unpack", None)
    if callable(unpack):
        return plain(unpack())
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(plain(item) for item in value)
    return value


class Invocation:
    """Records how a D-Bus method call was answered."""

    def __init__(self) -> None:
        self.value: object = None
        self.error = ""

    def return_value(self, value: object) -> None:
        self.value = value

    def return_dbus_error(self, name: str, _message: str) -> None:
        self.error = name


class TrayMenuTests(unittest.TestCase):
    """The dbusmenu side of the tray, without a session bus."""

    def setUp(self) -> None:
        self.module = load_tray("menu")
        self.clicked: List[str] = []
        idle = mock.patch.object(self.module.GLib, "idle_add", lambda function: function())
        idle.start()
        self.addCleanup(idle.stop)
        self.menu: Menu = self.module.Menu(self.clicked.append)
        sub = helpers.MenuItem("net", "Network_1", children=(helpers.MenuItem("a", "A"), helpers.MenuItem("b", "B")))
        self.menu.set_items([helpers.MenuItem("open", "Open"), helpers.MenuItem("-", ""), sub])
        self.data = self.module.GLib.Variant("s", "")

    def call(self, method: str, signature: str = "()", *args: object) -> Invocation:
        invocation = Invocation()
        params = self.module.GLib.Variant(signature, args)
        self.menu.handle(self.module.INTERFACE, method, params, invocation)
        return invocation

    def props(self, item_id: int) -> Dict[str, object]:
        return {name: value.unpack() for name, value in self.menu.item_props(item_id).items()}

    def test_items_are_numbered_depth_first(self) -> None:
        self.assertEqual(
            {i: children for i, (_, children) in self.menu.nodes.items()},
            {0: [1, 2, 3], 1: [], 2: [], 3: [4, 5], 4: [], 5: []},
        )

    def test_a_new_layout_only_when_the_items_change(self) -> None:
        revision = self.menu.revision
        self.assertFalse(self.menu.set_items(list(self.menu.items)))
        self.assertEqual(self.menu.revision, revision)
        self.assertTrue(self.menu.set_items([helpers.MenuItem("open", "Open")]))
        self.assertEqual(self.menu.revision, revision + 1)

    def test_item_properties(self) -> None:
        self.assertEqual(self.props(2)["type"], "separator")
        self.assertEqual(self.props(3)["label"], "Network__1")  # "_" would be a mnemonic
        self.assertEqual(self.props(3)["children-display"], "submenu")
        self.assertEqual(self.props(0), {"children-display": "submenu"})

    def test_only_leaves_are_clicked(self) -> None:
        for item_id, event in ((3, "clicked"), (4, "clicked"), (1, "hovered")):
            self.call("Event", "(isvu)", item_id, event, self.data, 0)
        self.assertEqual(self.clicked, ["a"])

    def test_unknown_items_are_reported(self) -> None:
        events = [(1, "clicked", self.data, 0), (99, "clicked", self.data, 0)]
        group = self.call("EventGroup", "(a(isvu))", events)
        self.assertEqual(self.clicked, ["open"])
        unpack = getattr(group.value, "unpack", None)
        self.assertEqual(unpack() if callable(unpack) else None, ([99],))
        self.assertEqual(self.call("GetLayout", "(iias)", 99, -1, []).error, self.module.INVALID_ARGS)
        self.assertEqual(self.call("GetProperty", "(is)", 1, "nope").error, self.module.INVALID_ARGS)
        self.assertTrue(self.call("Nope").error.endswith("UnknownMethod"))

    def test_the_layout_nests_what_is_below_an_item(self) -> None:
        self.assertEqual(
            plain(self.call("GetLayout", "(iias)", 3, -1, []).value),
            (
                self.menu.revision,
                (
                    3,
                    {"label": "Network__1", "enabled": True, "visible": True, "children-display": "submenu"},
                    [
                        (4, {"label": "A", "enabled": True, "visible": True}, []),
                        (5, {"label": "B", "enabled": True, "visible": True}, []),
                    ],
                ),
            ),
        )

    def test_a_radio_item_says_whether_it_is_chosen(self) -> None:
        choices = [helpers.MenuItem("a", "A", toggle="radio", checked=True), helpers.MenuItem("b", "B", toggle="radio")]
        self.menu.set_items(choices)
        self.assertEqual((self.props(1)["toggle-type"], self.props(1)["toggle-state"]), ("radio", 1))
        self.assertEqual(self.props(2)["toggle-state"], 0)

    def test_properties_of_several_items_skip_unknown_ones(self) -> None:
        reply = self.call("GetGroupProperties", "(aias)", [2, 99, 0], [])
        self.assertEqual(
            plain(reply.value), ([(2, {"type": "separator", "visible": True}), (0, {"children-display": "submenu"})],)
        )
        self.assertEqual(plain(self.call("GetProperty", "(is)", 4, "label").value), ("A",))

    def test_nothing_needs_a_refresh_before_a_submenu_opens(self) -> None:
        self.assertEqual(plain(self.call("AboutToShow", "(i)", 3).value), (False,))
        self.assertEqual(plain(self.call("AboutToShowGroup", "(ai)", [3]).value), ([], []))

    def test_events_other_than_clicks_do_nothing(self) -> None:
        group = self.call("EventGroup", "(a(isvu))", [(1, "hovered", self.data, 0), (4, "opened", self.data, 0)])
        self.assertEqual((plain(group.value), self.clicked), (([],), []))

    def test_the_menus_own_properties(self) -> None:
        def ask(method: str, signature: str, *args: object) -> Invocation:
            invocation = Invocation()
            params = self.module.GLib.Variant(signature, args)
            # As Gio calls it, with the connection, the sender and the path first.
            self.menu.call(None, ":1.5", self.module.MENU_PATH, self.module.PROPERTIES, method, params, invocation)  # type: ignore[arg-type]
            return invocation

        everything = {"Version": 3, "TextDirection": "ltr", "Status": "normal", "IconThemePath": []}
        self.assertEqual(plain(ask("GetAll", "(s)", self.module.INTERFACE).value), (everything,))
        self.assertEqual(plain(ask("Get", "(ss)", self.module.INTERFACE, "Version").value), (3,))
        self.assertTrue(ask("Get", "(ss)", self.module.INTERFACE, "Nope").error.endswith("UnknownProperty"))


class TrayIconTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tray = load_tray()

    def icon(self, use_icon_names: bool) -> TrayIcon:
        """A TrayIcon with no session bus; emitted item signals go to self.signals."""
        with mock.patch.object(self.tray.Gio, "bus_get_sync", side_effect=self.tray.GLib.Error()):
            icon: TrayIcon = self.tray.TrayIcon("twinfi", "Hotspot", print, print, use_icon_names=use_icon_names)
        self.signals: List[str] = []
        emit = mock.patch.object(icon, "_emit_item", lambda signal, params=None: self.signals.append(signal))
        emit.start()
        self.addCleanup(emit.stop)
        return icon

    def prop(self, icon: TrayIcon, name: str) -> object:
        value: object = icon._item_props()[name].unpack()
        if name == "IconPixmap":  # GLib unpacks "ay" as a list of ints
            assert isinstance(value, list)
            value = [(w, h, bytes(data)) for w, h, data in value]
        return value

    def test_icon_theme_path_is_never_sent(self) -> None:
        # Quickshell reads IconThemePath as a flat folder, so a theme tree there
        # shows a "missing icon" picture instead of the icon.
        for use_icon_names in (True, False):
            icon = self.icon(use_icon_names)
            icon.update(helpers.TRAY_ICON_ON, "t", "b", [], [(1, 1, b"\0\0\0\0")])
            self.assertEqual(self.prop(icon, "IconThemePath"), "")

    def test_installed_icons_go_out_by_name_with_pixmaps(self) -> None:
        icon = self.icon(True)
        pixmaps = [(1, 1, b"\xff\0\0\0")]
        icon.update(helpers.TRAY_ICON_ON, "t", "b", [], pixmaps)
        self.assertEqual(self.prop(icon, "IconName"), helpers.TRAY_ICON_ON)
        self.assertEqual(self.prop(icon, "IconPixmap"), pixmaps)

    def test_without_installed_icons_only_pixmaps_go_out_and_changes_still_show(self) -> None:
        icon = self.icon(False)
        on, off = [(1, 1, b"\xff\0\0\0")], [(1, 1, b"\x80\0\0\0")]
        icon.update(helpers.TRAY_ICON_ON, "t", "b", [], on)
        self.assertEqual(self.signals.count("NewIcon"), 1)
        self.assertEqual(self.prop(icon, "IconName"), "")
        self.assertEqual(self.prop(icon, "IconPixmap"), on)
        tooltip = self.prop(icon, "ToolTip")
        assert isinstance(tooltip, tuple)
        self.assertEqual(tooltip[0], "")

        icon.update(helpers.TRAY_ICON_OFF, "t", "b", [], off)
        self.assertEqual(self.signals.count("NewIcon"), 2)
        self.assertEqual(self.prop(icon, "IconName"), "")
        self.assertEqual(self.prop(icon, "IconPixmap"), off)

        icon.update(helpers.TRAY_ICON_OFF, "t", "b", [], off)  # same icon: no signal
        self.assertEqual(self.signals.count("NewIcon"), 2)
        icon.update(helpers.TRAY_ICON_ERROR, "t", "b", [], on)
        self.assertEqual(self.signals.count("NewIcon"), 3)


class TrayIconsInstalledTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def install(self, data_dir: str, names: Sequence[str] = helpers.TRAY_ICONS) -> None:
        apps = self.root / data_dir / "icons/hicolor/symbolic/apps"
        apps.mkdir(parents=True, exist_ok=True)
        for name in names:
            (apps / f"{name}.svg").write_text("<svg/>")

    def installed(self, **env: str) -> bool:
        env.setdefault("XDG_DATA_HOME", str(self.root / "home"))
        return helpers.tray_icons_installed(env)

    def test_found_in_a_system_data_dir(self) -> None:
        dirs = f"{self.root / 'a'}:{self.root / 'b'}"
        self.assertFalse(self.installed(XDG_DATA_DIRS=dirs))
        self.install("b")
        self.assertTrue(self.installed(XDG_DATA_DIRS=dirs))

    def test_found_in_the_user_data_dir(self) -> None:
        self.install("home")
        self.assertTrue(self.installed(XDG_DATA_DIRS=str(self.root / "a")))
        self.assertFalse(self.installed(XDG_DATA_HOME=str(self.root / "other"), XDG_DATA_DIRS=str(self.root / "a")))

    def test_every_tray_icon_is_needed(self) -> None:
        # An older install without the off and error icons would show a missing icon.
        self.install("a", [helpers.TRAY_ICON_ON])
        self.assertFalse(self.installed(XDG_DATA_DIRS=str(self.root / "a")))

    def test_default_dirs_and_relative_entries(self) -> None:
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda p: str(p).startswith("/usr/share/")):
            self.assertTrue(helpers.tray_icons_installed({"XDG_DATA_HOME": str(self.root)}))
            self.assertFalse(helpers.tray_icons_installed({"XDG_DATA_DIRS": "relative/share"}))


class ActionQueueTests(unittest.TestCase):
    """What was clicked while another action runs waits for its turn, instead of being refused."""

    def test_one_at_a_time_in_the_order_clicked(self) -> None:
        queue = ActionQueue()
        started: List[str] = []
        for name in ("first", "second", "third"):
            queue.add(functools.partial(started.append, name))
        self.assertEqual(started, ["first"])
        queue.next()
        self.assertEqual(started, ["first", "second"])
        queue.next()
        self.assertEqual(started, ["first", "second", "third"])
        self.assertTrue(queue.busy)
        queue.next()
        self.assertFalse(queue.busy)

    def test_after_the_last_one_ended_the_next_starts_at_once(self) -> None:
        queue = ActionQueue()
        started: List[str] = []
        queue.add(lambda: started.append("first"))
        queue.next()
        queue.add(lambda: started.append("second"))
        self.assertEqual(started, ["first", "second"])


class RefresherTests(unittest.TestCase):
    """The status shown after an action was read after it."""

    def setUp(self) -> None:
        self.read = 0
        self.refresher = Refresher(self._read)

    def _read(self) -> None:
        self.read += 1

    def test_the_timer_doesnt_ask_while_an_answer_is_on_its_way(self) -> None:
        self.refresher.refresh()
        self.refresher.refresh()
        self.assertEqual(self.read, 1)
        self.assertTrue(self.refresher.arrived())
        self.refresher.refresh()
        self.assertEqual(self.read, 2)

    def test_after_an_action_an_older_answer_isnt_shown_and_a_new_one_is_read(self) -> None:
        self.refresher.refresh()  # the timer's: read before the action ended
        self.refresher.refresh_now()
        self.assertEqual(self.read, 1)
        self.assertFalse(self.refresher.arrived(), "it shows how things were before the action")
        self.assertEqual(self.read, 2)
        self.assertTrue(self.refresher.arrived())
        self.assertEqual(self.read, 2)

    def test_after_an_action_with_nothing_on_its_way(self) -> None:
        self.refresher.refresh_now()
        self.assertEqual(self.read, 1)
        self.assertTrue(self.refresher.arrived())


class HeardTests(unittest.TestCase):
    """A command whose lines are shown while it runs."""

    def run_script(
        self, script: str, stdin: Optional[str] = None, timeout: float = 20
    ) -> Tuple[List[str], int, str, str]:
        heard: List[str] = []
        done = backend._run_heard([sys.executable, "-c", script], stdin, timeout, heard.append)
        return heard, done.returncode, done.stdout, done.stderr

    def test_each_line_while_it_runs(self) -> None:
        """The command ends only once its first line was heard."""
        with tempfile.TemporaryDirectory() as folder:
            sign = Path(folder) / "heard"
            script = (
                "import pathlib, time; print('first', flush=True)\n"
                f"while not pathlib.Path({str(sign)!r}).exists(): time.sleep(0.01)\n"
            )
            done = backend._run_heard([sys.executable, "-c", script], None, 20, lambda line: sign.write_text(line))
            self.assertEqual((done.returncode, sign.read_text()), (0, "first"))

    def test_all_it_said_and_was_given(self) -> None:
        script = "import sys; print(input()); print('\\033[91mred\\033[0m'); print('oh', file=sys.stderr); sys.exit(3)"
        self.assertEqual(
            self.run_script(script, "secret\n"), (["secret", "red"], 3, "secret\n\x1b[91mred\x1b[0m\n", "oh\n")
        )

    def test_one_that_ends_before_it_reads(self) -> None:
        self.assertEqual(self.run_script("import sys; sys.exit(126)", "x" * 1_000_000)[1], 126)

    def test_one_that_takes_too_long(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_script("import time; time.sleep(60)", timeout=0.2)


class StatusReaderTests(unittest.TestCase):
    """One twinfi is asked again and again."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.twinfi = Path(folder.name) / "twinfi"
        self.log = Path(folder.name) / "started"

    def reader(self, answer: str) -> backend.StatusReader:
        self.twinfi.write_text(
            f"#!{sys.executable}\nimport sys, time\nassert sys.argv[1:] == ['status', '--serve']\n"
            f"open({str(self.log)!r}, 'a').write('x')\nn = 0\nfor line in iter(sys.stdin.readline, ''):\n"
            f"    n += 1\n    {answer}\n",
            encoding="utf-8",
        )
        self.twinfi.chmod(0o755)
        reader = backend.StatusReader(str(self.twinfi))
        self.addCleanup(reader._end)
        return reader

    def started(self) -> int:
        return len(self.log.read_text(encoding="utf-8"))

    def test_the_same_one_answers_each_time(self) -> None:
        reader = self.reader("print(n, flush=True)")
        self.assertEqual([reader.read() for _ in range(3)], [1, 2, 3])
        self.assertEqual(self.started(), 1)

    def test_one_that_ends_is_started_again(self) -> None:
        reader = self.reader("print(n, flush=True); sys.exit()")
        self.assertEqual(reader.read(), 1)
        self.assertIsNone(reader.read())
        self.assertEqual((reader.read(), self.started()), (1, 2))

    def test_after_an_update_the_new_one_answers(self) -> None:
        reader = self.reader("print('1', flush=True)")
        self.assertEqual(reader.read(), 1)
        new = self.twinfi.with_name("new")
        new.write_text(self.twinfi.read_text(encoding="utf-8").replace("'1'", "'2'"), encoding="utf-8")
        new.chmod(0o755)
        new.replace(self.twinfi)
        self.assertEqual(reader.read(), 2)

    def test_one_started_in_the_middle_of_an_update_is_started_again(self) -> None:
        """It may have read files that were still the old ones."""
        reader = self.reader("print('1', flush=True)")
        reader.read()
        reader.read()
        self.assertEqual((reader.settled, self.started()), (False, 1))
        with mock.patch.object(backend.StatusReader, "UPDATE_SECONDS", 0.0):
            reader.read()
            reader.read()
        self.assertEqual((reader.settled, self.started()), (True, 2))

    def test_an_update_while_the_app_runs(self) -> None:
        b = backend.TwinfiBackend("/nonexistent/twinfi")

        def updated_to(version: object, settled: bool = True) -> str:
            b._reader.settled = settled
            with mock.patch.object(b._reader, "read", return_value={**documents.status(), "version": version}):
                b.status()
            return b.updated_to

        self.assertEqual(updated_to(__version__), "")
        self.assertEqual(updated_to("99.0", settled=False), "")  # its other files may be on their way
        self.assertEqual(updated_to("99.0"), "99.0")
        with mock.patch.object(b._reader, "read", return_value={"version": "99.1", "new": "document"}):
            self.assertIsNone(b.status())
        self.assertEqual(b.updated_to, "99.1")  # said also when this app can't read the rest
        self.assertEqual(updated_to(5), "99.1")
        self.assertEqual(updated_to(__version__), "")  # put back

    def test_another_installation_is_not_an_update(self) -> None:
        """Restarting would change nothing, and the app would do it again and again."""
        b = backend.TwinfiBackend("/nonexistent/twinfi")
        b._reader.settled = True
        with mock.patch.object(b._reader, "read", return_value=documents.status(version="99.0")):
            for _ in range(2):
                b.status()
        self.assertEqual(b.updated_to, "")

    def test_what_starts_the_app_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "twinfi-gtk"
            app.touch(0o755)
            with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
                self.assertEqual(helpers.restart_command(str(app), False), [str(app)])
                self.assertEqual(helpers.restart_command(str(app), True), [str(app), "--background"])
                self.assertIsNone(helpers.restart_command("/x/twinfi_gui/__main__.py", False))
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                self.assertEqual(helpers.restart_command("/x/twinfi_gui/__main__.py", False), [str(app)])

    def test_one_that_does_not_answer(self) -> None:
        reader = self.reader("time.sleep(60)")
        with mock.patch.object(backend.StatusReader, "ANSWER_SECONDS", 0.3):
            self.assertIsNone(reader.read())

    def test_none_or_nonsense(self) -> None:
        self.assertIsNone(backend.StatusReader("/nonexistent/twinfi").read())
        self.assertIsNone(self.reader("print('what', flush=True)").read())

    def test_the_app_falls_back_to_one_for_each(self) -> None:
        status = documents.status()
        with mock.patch.object(subprocess, "run", return_value=completed(out=json.dumps(status))) as run:
            self.assertEqual(backend.TwinfiBackend("/nonexistent/twinfi").status(), status)
        self.assertEqual(run.call_args[0][0][1:], ["status", "--json"])


class ConnectingTests(unittest.TestCase):
    def test_the_step_and_the_seconds(self) -> None:
        attempt = Connecting(100.0)
        self.assertEqual((attempt.about(100.4), attempt.begun), ("Connecting… 0 s", False))
        attempt.heard("Connecting the VPN home…")
        self.assertFalse(attempt.begun, "nothing to cancel yet")
        attempt.heard(f"{VPN_STEP}Reaching the server")
        attempt.heard("12:00:00 TLS: hello")
        attempt.heard("  ")
        self.assertEqual((attempt.about(107.9), attempt.begun), ("Reaching the server… 7 s", True))
        self.assertEqual(len(attempt.lines), 3)

    def test_the_log_from_its_start(self) -> None:
        attempt = Connecting(0)
        seen: List[str] = []
        attempt.heard("one")
        attempt.follow(seen.append)
        attempt.heard("two")
        attempt.ended("The server didn't answer.")
        self.assertEqual(seen, ["one", "two", "The server didn't answer."])
        self.assertEqual((attempt.over, attempt.error), (True, "The server didn't answer."))

    def test_how_it_ends(self) -> None:
        for cancelled, error, last, shown in ((False, "", "Connected", ""), (True, "It was stopped.", "Cancelled", "")):
            attempt = Connecting(0)
            attempt.cancelled = cancelled
            attempt.ended(error)
            self.assertEqual((attempt.lines[-1], attempt.error), (last, shown))

    def test_a_log_without_end(self) -> None:
        attempt = Connecting(0)
        for number in range(5000):
            attempt.heard(str(number))
        self.assertEqual((len(attempt.lines), attempt.lines[-1]), (1000, "4999"))


if __name__ == "__main__":
    unittest.main()
