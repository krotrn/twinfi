"""The page for phones in a real browser of a phone's size, with its real server and login.

Skipped unless TWINFI_BROWSER names a Chrome or Chromium (``google-chrome``, or its path) and
playwright is installed. With TWINFI_SCREENSHOTS, a folder, each test leaves pictures there.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import unittest
import unittest.mock as mock
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence

from tests import documents
from tests.support import isolate_paths
from twinfi_cli.config import model, store
from twinfi_cli.core import shell
from twinfi_cli.net import phoneweb
from twinfi_cli.schema import GuestJson, Status, VpnJson
from twinfi_cli.services import phone

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Dialog, Locator, Page, Playwright

BROWSER = os.environ.get("TWINFI_BROWSER", "")
SCREENSHOTS = os.environ.get("TWINFI_SCREENSHOTS", "")
PHONE, TV, ODD = "aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:02", "aa:bb:cc:dd:ee:03"
PASSWORD = "correct horse"
ODD_NAME = "<img src=x onerror=document.title='hacked'> a tablet with a name that is a good deal too long for a phone"
GUESTS = "Visitors"
SOON = 5000  # milliseconds


class Hotspot:
    """What the page's commands change, and its status shows."""

    def __init__(self) -> None:
        self.paused: List[str] = []
        self.blocked: List[str] = []
        self.guest = False
        self.fails = ""
        self.names = {PHONE: "My phone", TV: "TV", ODD: ODD_NAME}
        self.prints: Dict[str, object] = {}
        self.ran: List[List[str]] = []
        self.launched: List[List[str]] = []
        self.vpn: Optional[VpnJson] = None

    def run_twinfi(self, argv: Sequence[str]) -> shell.Result:
        self.ran.append(list(argv))
        if self.fails:
            return shell.Result(list(argv), 1, "", f"  ✘  {self.fails}\n")
        if argv[0] in self.prints:
            return shell.Result(list(argv), 0, json.dumps(self.prints[argv[0]]), "")
        if argv[0] == "guest":
            self.guest = argv[1] == "on"
            return shell.Result(list(argv), 0, "{}", "")
        if argv[0] == "vpn":
            self.vpn = None if argv[1] == "off" else documents.vpn(None if "--all" in argv else list(argv[3:]))
            return shell.Result(list(argv), 0, "  ✔  The VPN is set\n", "")
        if argv[1] not in ("pause", "resume", "disconnect", "unblock") or argv[0] != "clients":
            return self.set(argv)
        what, mac = argv[1], argv[-1]
        listed = self.paused if what in ("pause", "resume") else self.blocked
        (listed.remove if what in ("resume", "unblock") else listed.append)(mac)
        config = store.load()  # as the command does: the page reads the settings too
        model.set_field(config, "paused_macs", ",".join(self.paused))
        store.save(config)
        return shell.Result(list(argv), 0, f"  ✔  {what} {mac}\n", "")

    def set(self, argv: Sequence[str]) -> shell.Result:
        """What the page shows of the settings, it reads from them."""
        config = store.load()
        if argv[0] == "sites" and argv[1] == "ads":
            model.set_field(config, "block_ads", argv[2])
        elif argv[0] == "sites":
            mac = argv[3] if argv[2] == "--device" else None
            model.set_site_blocked(config, argv[-1], argv[1] == "block", mac)
        elif argv[1] == "name":
            self.names[argv[3]] = argv[4]
        elif argv[1] == "limit":
            model.set_limit(config, argv[2], int(argv[3]))
        elif argv[1] == "cap":
            model.set_cap(config, argv[2], int(argv[3][:-2]))
        store.save(config)
        return shell.Result(list(argv), 0, "  ✔  Set\n", "")

    def status(self) -> Status:
        guest: GuestJson = {
            "interface": "wlo1_gu",
            "ssid": GUESTS,
            "subnet": "192.168.43.0/24",
            "gateway": "192.168.43.1",
        }
        names = self.names
        status = documents.status(
            hotspot=documents.hotspot(ssid="Home hotspot", blocked=self.blocked, guest=guest if self.guest else None),
            clients=[
                documents.client(mac=mac, name=name, used_bytes=1_500_000, paused=mac in self.paused)
                for mac, name in names.items()
                if mac not in self.blocked
            ],
            vpn=self.vpn,
            vpns=[
                {
                    "name": "wg0",
                    "kind": "wireguard",
                    "up": True,
                    "imported": False,
                    "wanted": False,
                    "connecting": False,
                }
            ],
        )
        status["config"]["device_names"] = names
        return status


@unittest.skipUnless(BROWSER, "browser tests: set TWINFI_BROWSER=google-chrome (needs playwright)")
class PhonePageTests(unittest.TestCase):
    playwright: Playwright
    browser: Browser

    @classmethod
    def setUpClass(cls) -> None:
        from playwright.sync_api import sync_playwright

        program = shutil.which(BROWSER)
        assert program is not None, f"no {BROWSER}"
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch(executable_path=program, args=["--no-sandbox"])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self) -> None:
        isolate_paths(self)
        self.hotspot = Hotspot()
        phone.save(on=True, devices=[PHONE])
        phone.set_password(PASSWORD)
        phone.ensure_certificate("127.0.0.1")
        join = {"ssid": GUESTS, "password": "come on in", "hidden": False}
        own = {"ssid": "Home hotspot", "password": "hotspot pass", "hidden": False, "restart_needed": False}
        for name, does in (
            ("status", self.hotspot.status),
            ("current", lambda: None),
            ("guest_join", lambda _: join),
            ("join_details", lambda _: own),
        ):
            patcher = mock.patch(f"twinfi_cli.services.hotspot.{name}", side_effect=does)
            patcher.start()
            self.addCleanup(patcher.stop)
        code = [[(x * y + x) % 3 == 0 for x in range(29)] for y in range(29)]  # without needing qrcode
        patcher = mock.patch.object(phone, "qr_matrix", return_value=code)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.desk = phone.Desk(self.hotspot.run_twinfi, lambda argv: self.hotspot.launched.append(list(argv)))
        listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://127.0.0.1:{listener.getsockname()[1]}"
        server = phoneweb.PhoneServer(listener, phone.tls_context(), self.desk.answer, lambda _ip: PHONE)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.page = self.open_page(390, 844)

    def open_page(self, width: int, height: int) -> Page:
        context = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=2,
            is_mobile=True,
            has_touch=True,
            color_scheme="dark",
            ignore_https_errors=True,  # the computer made the certificate itself
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(SOON)
        self.wrong: List[str] = []  # what the page itself gets wrong: a refused script or style is one too
        page.on("pageerror", lambda error: self.wrong.append(str(error)))
        page.on("console", lambda said: self.wrong.append(said.text) if "Content Security" in said.text else None)
        page.goto(self.url)
        return page

    # ── what a finger and an eye do ───────────────────────────────────────────

    def press(self, name: str) -> None:
        self.page.get_by_role("button", name=name, exact=True).tap()

    def sees(self, text: str) -> None:
        self.page.get_by_text(text).first.wait_for(state="visible")

    def gone(self, text: str) -> None:
        self.page.get_by_text(text).first.wait_for(state="hidden")

    def log_in(self, password: str = PASSWORD) -> None:
        self.page.get_by_label("Password", exact=True).fill(password)
        self.press("Log in")

    def picture(self, name: str) -> None:
        if SCREENSHOTS:
            Path(SCREENSHOTS).mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(Path(SCREENSHOTS, f"phone-page-{name}.png")))

    def assert_fits(self) -> None:
        wide = self.page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertEqual(wide, 0, "it can be moved sideways")
        small = self.page.evaluate(
            "[...document.querySelectorAll('button')].filter(b => b.offsetParent)"
            ".filter(b => b.offsetHeight < 40 || b.offsetWidth < 40).map(b => b.textContent)"
        )
        self.assertEqual(small, [], "too small for a finger")

    def tearDown(self) -> None:
        self.assertEqual(self.wrong, [])
        self.assertNotEqual(self.page.title(), "hacked")

    # ── tests ─────────────────────────────────────────────────────────────────

    def test_logging_in_and_out(self) -> None:
        self.assert_fits()
        self.picture("login")
        self.log_in("wrong")
        self.sees("Wrong password.")
        self.assertEqual(self.page.get_by_label("Password", exact=True).input_value(), "")
        self.assertFalse(self.page.locator("#control").is_visible())
        self.log_in()
        self.sees("Home hotspot")
        self.sees("3 devices")
        self.page.reload()
        self.sees("Home hotspot")
        self.press("Log out")
        self.page.get_by_label("Password", exact=True).wait_for()
        self.page.reload()
        self.page.get_by_label("Password", exact=True).wait_for()
        self.assertFalse(self.page.locator("#control").is_visible())

    def test_devices(self) -> None:
        self.log_in()
        self.sees("This phone")
        self.assertEqual(self.page.get_by_text(ODD_NAME, exact=True).count(), 1, "a name is text, whatever is in it")
        for button in ("Pause My phone", "Block My phone"):  # it would lock itself out
            self.assertEqual(self.page.get_by_role("button", name=button).count(), 0)
        self.assert_fits()
        self.picture("devices")
        self.press("Pause TV")
        self.sees("Paused: no internet")
        self.press("Resume TV")
        self.gone("Paused: no internet")
        self.assertEqual([[*argv[1:]] for argv in self.hotspot.ran], [["pause", TV], ["resume", TV]])

    def test_blocking_asks_first(self) -> None:
        self.log_in()
        asked: List[str] = []

        def no(dialog: Dialog) -> None:
            asked.append(dialog.message)
            dialog.dismiss()

        self.page.once("dialog", no)
        self.press("Block TV")
        self.assertIn("Block TV?", asked[0])
        self.assertEqual(self.hotspot.ran, [])
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.press("Block TV")
        self.page.get_by_role("heading", name="Blocked").wait_for()
        self.press("Unblock TV")
        self.page.get_by_role("heading", name="Blocked").wait_for(state="hidden")
        self.assertEqual([argv[1] for argv in self.hotspot.ran], ["disconnect", "unblock"])

    def test_guests(self) -> None:
        self.log_in()
        self.press("Turn on the guest network")
        self.press("Add a guest")
        self.sees("come on in")
        self.page.get_by_role("img", name="QR code to join the guest network").wait_for()
        self.assert_fits()
        self.page.get_by_role("button", name="Hide", exact=True).scroll_into_view_if_needed()
        self.picture("guest")
        self.press("Hide")
        self.gone("come on in")
        self.assertNotIn("come on in", self.page.content())

    def test_sharing_the_wifi(self) -> None:
        self.log_in()
        self.press("Share the Wi-Fi")
        again = self.page.get_by_label("The password of this page", exact=True)
        again.fill("wrong")
        self.press("Show")
        self.sees("Wrong password.")
        self.assertEqual(again.input_value(), "")
        self.sees("This phone")  # still logged in
        again.fill(PASSWORD)
        self.press("Show")
        self.sees("hotspot pass")
        self.page.get_by_role("img", name="QR code to join the hotspot").wait_for()
        self.assertFalse(again.is_visible())
        self.assert_fits()
        self.picture("share")
        self.press("Hide")
        self.gone("hotspot pass")
        self.assertNotIn("hotspot pass", self.page.content())

    def test_the_wifi_password_goes_when_the_page_does(self) -> None:
        self.log_in()
        self.press("Share the Wi-Fi")
        self.page.get_by_label("The password of this page", exact=True).fill(PASSWORD)
        self.press("Show")
        self.sees("hotspot pass")
        self.page.evaluate("""() => {
            Object.defineProperty(document, "hidden", { value: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        }""")
        self.gone("hotspot pass")
        self.assertNotIn("hotspot pass", self.page.content())

    def opens(self, name: str) -> None:
        self.page.get_by_role("button", name=name).tap()
        self.page.get_by_role("button", name="Back").wait_for()

    def field(self, label: str) -> Locator:
        return self.page.get_by_label(label).locator("visible=true")

    def test_a_devices_settings(self) -> None:
        self.log_in()
        self.opens("Settings of TV")
        self.assertFalse(self.page.get_by_role("button", name="Pause TV").is_visible())
        self.field("Name").fill("Living room")
        self.field("Speed limit").fill("7.5")
        self.field("Data cap").fill("1.5")
        self.page.wait_for_timeout(5500)  # what is typed stays when the page asks the computer again
        self.assertEqual(self.field("Name").input_value(), "Living room")
        self.press("Save")
        self.sees("Saved")
        self.page.get_by_role("heading", name="Living room").wait_for()
        set_now = [["name", "--", TV, "Living room"], ["limit", TV, "7500"], ["cap", TV, "1500MB"]]  # not the hours
        self.assertEqual([argv[1:] for argv in self.hotspot.ran], set_now)
        self.field("Site or app").fill("TikTok")
        self.press("Block it")
        self.page.get_by_role("button", name="Unblock TikTok").wait_for()
        self.assert_fits()
        self.picture("device")
        self.press("Unblock TikTok")
        self.page.get_by_role("button", name="Unblock TikTok").wait_for(state="detached")
        self.press("Back")
        self.sees("Living room")
        self.opens("Settings of Living room")
        self.assertEqual(self.field("Speed limit").input_value(), "7.5")
        self.page.go_back()  # as the phone's own back does
        self.page.get_by_role("button", name="Pause Living room").wait_for()

    def test_a_wrong_value_is_said_and_stays(self) -> None:
        self.log_in()
        self.opens("Settings of TV")
        self.hotspot.fails = "Too fast."
        self.field("Speed limit").fill("8")
        self.press("Save")
        self.sees("Too fast.")
        self.assertEqual(self.field("Speed limit").input_value(), "8")

    def test_turning_the_guest_network_off(self) -> None:
        self.log_in()
        self.press("Turn on the guest network")
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.press("Turn it off")
        self.page.get_by_role("button", name="Turn on the guest network").wait_for()
        self.assertEqual(self.hotspot.ran[-1], ["guest", "off"])

    def test_the_vpn(self) -> None:
        self.log_in()
        self.opens("VPN")
        self.press("Turn it on")
        self.sees("go through this computer's VPN")
        self.page.get_by_label("Only these").check()
        self.press("Save")
        self.sees("Choose a device first.")
        self.page.get_by_label("TV", exact=True).check()
        self.press("Save")
        self.sees("The VPN is set")
        self.assertTrue(self.page.get_by_label("TV", exact=True).is_checked())
        self.assert_fits()
        self.picture("vpn")
        self.press("Turn it off")
        self.sees("this computer's own connection")
        self.assertEqual([argv[1:] for argv in self.hotspot.ran], [["on", "--all"], ["on", "--only", TV], ["off"]])

    def test_sites_and_ads(self) -> None:
        self.log_in()
        self.opens("Blocked sites and ads")
        self.field("Site or app").fill("https://www.example.com/page")
        self.press("Block it")
        self.page.get_by_role("button", name="Unblock example.com").wait_for()
        self.press("Block ads")
        self.sees("Ads and trackers are blocked.")
        self.assert_fits()
        self.picture("sites")
        self.press("Unblock example.com")
        self.page.get_by_role("button", name="Unblock example.com").wait_for(state="detached")
        self.field("Site or app").fill("not a site")
        self.press("Block it")
        self.sees("isn't a site")

    def test_usage(self) -> None:
        today = date.today()
        self.hotspot.prints["usage"] = {
            (today - timedelta(days=back)).isoformat(): {TV: (back * 7 % 11) * 300_000_000, PHONE: 200_000_000}
            for back in range(30)
        }
        self.log_in()
        self.opens("Usage")
        self.sees("Today: 200 MB")
        self.assert_fits()
        self.picture("usage")
        chart = self.page.locator("#usage-chart svg")
        box = chart.bounding_box()
        assert box is not None
        self.page.mouse.move(box["x"] + box["width"] * 28.5 / 30, box["y"] + 20)
        self.sees("2.3 GB")  # yesterday, both
        self.page.get_by_label("Show").select_option("My phone")
        self.sees("Today: 200 MB")

    def test_nothing_used_yet(self) -> None:
        self.hotspot.prints["usage"] = {}
        self.log_in()
        self.opens("Usage")
        self.sees("Nothing yet")

    def test_why_it_is_slow(self) -> None:
        why: Dict[str, object] = {"cause": "band", "title": "The hotspot is on 2.4 GHz", "device": None, "settings": {}}
        why.update(
            detail="It is slower and more crowded than 5 GHz.", fix="Let the computer join the router's 5 GHz network."
        )
        speed = {"internet_mbps": 41.5, "devices": {}, "problem": None}
        self.hotspot.prints["why-slow"] = {"active": True, "findings": [why], "speed": speed}
        self.log_in()
        self.opens("Why is it slow?")
        self.press("Check now")
        self.sees("The hotspot is on 2.4 GHz")
        self.press("Measure the speed too")
        self.sees("41.5 Mbit/s")
        self.assert_fits()
        self.picture("slow")
        self.assertEqual(self.hotspot.ran, [["why-slow", "--json"], ["why-slow", "--json", "--speed"]])
        self.hotspot.prints["why-slow"] = {"active": True, "findings": [], "speed": None}
        self.press("Check now")
        self.sees("Nothing in the hotspot slows it down")

    def test_restarting_and_stopping(self) -> None:
        self.log_in()
        self.opens("Restart or stop")
        again = self.page.get_by_label("Type the password of this page")
        again.fill("wrong")
        self.press("Stop the hotspot")
        self.sees("Wrong password.")
        self.assertEqual((again.input_value(), self.hotspot.launched), ("", []))
        self.assert_fits()
        self.picture("power")
        again.fill(PASSWORD)
        self.press("Stop the hotspot")
        self.sees("The hotspot is off. Start it again at the computer.")
        self.assertEqual(self.hotspot.launched, [["stop"]])
        self.assertFalse(self.page.locator("#control").is_visible())

    def test_the_enter_key_restarts_rather_than_stops(self) -> None:
        self.log_in()
        self.opens("Restart or stop")
        self.page.get_by_label("Type the password of this page").fill(PASSWORD)
        self.page.keyboard.press("Enter")
        self.sees("The hotspot restarts.")
        self.assertEqual(self.hotspot.launched, [["restart"]])

    def test_what_goes_wrong_is_said(self) -> None:
        self.log_in()
        self.hotspot.fails = "The hotspot is busy."
        self.press("Pause TV")
        self.sees("The hotspot is busy.")
        self.assertTrue(self.page.get_by_role("button", name="Pause TV").is_enabled())
        self.hotspot.fails = ""
        self.page.context.set_offline(True)
        self.press("Pause TV")
        self.sees("Is this phone still on the hotspot?")
        self.page.context.set_offline(False)
        phone.set_password("another one")  # whoever was logged in isn't now
        self.press("Pause TV")
        self.page.get_by_label("Password", exact=True).wait_for()

    def test_the_smallest_phones(self) -> None:
        self.page.close()
        self.page = self.open_page(320, 568)
        self.assert_fits()
        self.log_in()
        self.sees("This phone")
        self.press("Turn on the guest network")
        self.press("Add a guest")
        self.sees("come on in")
        self.assert_fits()
        self.hotspot.prints["usage"] = {date.today().isoformat(): {ODD: 123_400_000_000}}
        for part in ("Settings of TV", "VPN", "Blocked sites and ads", "Usage", "Why is it slow?", "Restart or stop"):
            with self.subTest(part):
                self.opens(part)
                self.page.wait_for_timeout(200)
                self.assert_fits()
                self.press("Back")


if __name__ == "__main__":
    unittest.main()
