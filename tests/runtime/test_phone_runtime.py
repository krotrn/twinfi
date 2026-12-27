"""The page a phone controls the hotspot with, on virtual radios: who reaches it, and what it does."""

from __future__ import annotations

import json
from typing import Dict, Tuple, cast

from tests.runtime.case import RuntimeCase, runtime, set_up, tear_down
from tests.runtime.lab import LAB_DIR, PASSWORD, SSID, Phone, inet, json_document, run, wait_until
from twinfi_cli.schema import PersonJson, PhoneJson, conforms

setUpModule = set_up
tearDownModule = tear_down


@runtime
class PhonePageTest(RuntimeCase):
    """Only an allowed phone, by the hotspot, with the password: then it sees and pauses devices."""

    needs = ("openssl", "ss")

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.twinfi, "phone", "off", check=False)

    def test_with_iptables(self) -> None:
        self.control()

    def test_with_nftables(self) -> None:
        self.hide_iptables()
        self.control()

    def ask(self, phone: Phone, what: str, **sent: str) -> Tuple[int, Dict[str, object]]:
        """What the page's script does: the status and the answer."""
        jar = str(LAB_DIR / f"{phone.name}.cookies")
        answer = phone.sh(
            *("curl", "-sk", "--max-time", "20", "-b", jar, "-c", jar, "-w", "\n%{http_code}"),
            *("-H", f"Origin: {self.address}", "-H", "Content-Type: application/json"),
            *("-d", json.dumps(sent), f"{self.address}/api/{what}"),
            check=False,
        )
        body, _, code = answer.stdout.rpartition("\n")
        return int(code or 0), cast(Dict[str, object], json_document(body)) if body else {}

    def opens(self, phone: Phone) -> bool:
        return phone.sh("curl", "-skf", "--max-time", "4", self.address, check=False).returncode == 0

    def control(self) -> None:
        hotspot = self.start()
        mine, other = self.phones
        for phone in self.phones:
            self.online(phone, hotspot)
            (LAB_DIR / f"{phone.name}.cookies").unlink(missing_ok=True)
        page = json_document(self.twinfi("phone", "on", mine.mac, "--json").stdout)
        assert conforms(page, PhoneJson) and page["address"] is not None and page["password"] is not None, page
        self.address = page["address"].rstrip("/")
        port = self.address.rpartition(":")[2]

        # Who reaches it: the phone that may, and neither another device nor the network this computer is on.
        wait_until(lambda: self.opens(mine), 30, "the page")
        self.assertIn("<html", mine.sh("curl", "-sk", self.address).stdout)
        self.assertFalse(self.opens(other), "a phone that isn't allowed opened it")
        outside = [self.address, f"https://{self.lab.up_v4}:{port}"]
        run(["ip", "-n", "twinfi-inet", "route", "replace", str(hotspot["subnet"]), "via", self.lab.up_v4])
        for address in outside:
            reached = inet("curl", "-sk", "--max-time", "3", address, check=False)
            self.assertNotEqual(reached.returncode, 0, f"the network outside opened {address}")
        # The part phones talk to runs without root.
        listening = run(["ss", "-Hltnp", f"sport = :{port}"]).stdout
        pid = listening.partition("pid=")[2].partition(",")[0]
        self.assertNotEqual(run(["stat", "-c", "%U", f"/proc/{pid}"]).stdout.strip(), "root", listening)

        # Nothing without the password.
        self.assertEqual(self.ask(mine, "status")[0], 401)
        self.assertNotEqual(self.ask(mine, "login", password="not the password")[0], 200)
        self.wait_and_log_in(mine, page["password"])
        code, status = self.ask(mine, "status")
        self.assertEqual(code, 200, status)
        self.assertIn(other.mac, json.dumps(status))
        self.assertEqual(self.ask(mine, "join")[0], 403)  # the hotspot's password only with the page's again
        code, own = self.ask(mine, "join", password=page["password"])
        self.assertEqual((code, own["ssid"], own["password"]), (200, SSID, PASSWORD))

        # What it does.
        url = self.lab.url(self.lab.server_v4)
        self.assertEqual(self.ask(mine, "act", action="pause", device=other.mac)[0], 200)
        self.assertNotEqual(other.curl(url, max_time=4).returncode, 0, "the paused phone has internet")
        self.assertEqual(self.ask(mine, "act", action="resume", device=other.mac)[0], 200)
        self.assertEqual(other.fetch(url), self.lab.up_v4)
        self.assertNotEqual(self.ask(mine, "act", action="stop", device=other.mac)[0], 200)
        self.assertTrue(self.status()["active"])

        # A guest on the guest network doesn't reach it, not even with an allowed phone.
        join = cast(PersonJson, json_document(self.twinfi("guest", "on", "Visitors", "--json").stdout))["join"]
        self.twinfi("phone", "add", other.mac)
        wait_until(lambda: self.opens(other), 15, "the page to open for the phone added")
        other.leave()
        other.join("Visitors", password=join["password"])
        other.dhcp()
        self.assertFalse(self.opens(other), "a guest opened it")

        self.twinfi("phone", "off")
        wait_until(lambda: not self.opens(mine), 15, "the page to be gone")
        self.twinfi("phone", "on")
        wait_until(lambda: self.opens(mine), 30, "the page to be back")
        self.stop_and_check()
        self.assertEqual(run(["pgrep", "-f", "twinfi.* phone serve"], check=False).stdout, "", "its server still runs")

    def test_restarting_and_stopping_from_it(self) -> None:
        """What the page asks for ends the page too, and goes on without it."""
        hotspot = self.start()
        mine, _ = self.phones
        self.online(mine, hotspot)
        (LAB_DIR / f"{mine.name}.cookies").unlink(missing_ok=True)
        page = json_document(self.twinfi("phone", "on", mine.mac, "--json").stdout)
        assert conforms(page, PhoneJson) and page["address"] is not None and page["password"] is not None, page
        self.address = page["address"].rstrip("/")
        wait_until(lambda: self.opens(mine), 30, "the page")
        self.wait_and_log_in(mine, page["password"])
        self.assertEqual(self.ask(mine, "act", action="limit", device=mine.mac, value="8000")[0], 200)
        self.assertEqual(self.ask(mine, "power", action="restart")[0], 403)
        self.assertEqual(self.ask(mine, "power", action="restart", password=page["password"])[0], 200)

        def restarted() -> bool:
            now = self.status()["hotspot"]
            return now is not None and now["started_at"] != hotspot["started_at"]

        wait_until(restarted, 60, "the hotspot to be started again")
        mine.leave()
        self.online(mine, self.status()["hotspot"] or hotspot)
        wait_until(lambda: self.opens(mine), 45, "the page after the restart")
        self.assertEqual(self.ask(mine, "status")[0], 401)  # it is another page: log in again
        self.wait_and_log_in(mine, page["password"])
        self.assertIn('"limit_kbps": 8000', json.dumps(self.ask(mine, "status")[1]))
        self.assertEqual(self.ask(mine, "power", action="stop", password=page["password"])[0], 200)
        wait_until(lambda: not self.status()["active"], 45, "the hotspot to be off")
        self.stop_and_check()

    def wait_and_log_in(self, phone: Phone, password: str) -> None:
        """After a wrong password it makes everyone wait a little."""
        wait_until(lambda: self.ask(phone, "login", password=password)[0] == 200, 30, "to be let in", poll=2)
