"""The page for phones in a real browser of a phone's size, with its real server and login.

Skipped unless TWINFI_BROWSER names a Chrome or Chromium (``google-chrome``, or its path) and
playwright is installed. With TWINFI_SCREENSHOTS, a folder, each test leaves pictures there.
"""

from __future__ import annotations

import os
import shutil
import socket
import threading
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import TYPE_CHECKING, List, Sequence

from tests import documents
from tests.support import isolate_paths
from twinfi_cli.config import model, store
from twinfi_cli.core import shell
from twinfi_cli.net import phoneweb
from twinfi_cli.schema import GuestJson, Status
from twinfi_cli.services import phone

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Dialog, Page, Playwright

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
        self.ran: List[List[str]] = []

    def run_twinfi(self, argv: Sequence[str]) -> shell.Result:
        self.ran.append(list(argv))
        if self.fails:
            return shell.Result(list(argv), 1, "", f"  ✘  {self.fails}\n")
        if argv[0] == "guest":
            self.guest = True
            return shell.Result(list(argv), 0, "{}", "")
        what, mac = argv[1], argv[-1]
        listed = self.paused if what in ("pause", "resume") else self.blocked
        (listed.remove if what in ("resume", "unblock") else listed.append)(mac)
        config = store.load()  # as the command does: the page reads the settings too
        model.set_field(config, "paused_macs", ",".join(self.paused))
        store.save(config)
        return shell.Result(list(argv), 0, f"  ✔  {what} {mac}\n", "")

    def status(self) -> Status:
        guest: GuestJson = {
            "interface": "wlo1_gu",
            "ssid": GUESTS,
            "subnet": "192.168.43.0/24",
            "gateway": "192.168.43.1",
        }
        names = {PHONE: "My phone", TV: "TV", ODD: ODD_NAME}
        status = documents.status(
            hotspot=documents.hotspot(ssid="Home hotspot", blocked=self.blocked, guest=guest if self.guest else None),
            clients=[
                documents.client(mac=mac, name=name, used_bytes=1_500_000, paused=mac in self.paused)
                for mac, name in names.items()
                if mac not in self.blocked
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
        self.desk = phone.Desk(self.hotspot.run_twinfi)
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


if __name__ == "__main__":
    unittest.main()
