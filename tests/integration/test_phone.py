"""End-to-end: `twinfi phone`, and the page it runs, against the fake toolchain."""

import json
import os
import socket
import subprocess
import sys
import unittest
import unittest.mock as mock
from typing import Dict, List, Sequence, cast

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli.core import paths, shell
from twinfi_cli.net import phoneport, phoneweb
from twinfi_cli.schema import PhoneJson
from twinfi_cli.services import hotspot, phone, phoneacts


class PhoneTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def ok(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return out + err

    def info(self, *argv: str) -> PhoneJson:
        return cast(PhoneJson, self._json(PhoneJson, "phone", *(argv or ("show",)), "--json"))

    def test_on_and_off(self) -> None:
        self.assertIn("can't control", self.ok("phone"))
        code, _, err = self.twinfi("phone", "on")
        self.assertEqual(code, 2)
        self.assertIn("Which phone", err)
        self.ok("clients", "name", PHONE, "Mia's phone")
        now = self.info("on", PHONE)
        password = now["password"] or ""
        self.assertGreaterEqual(len(password), 12)
        self.assertTrue(phone.is_password(password))
        self.assertEqual((now["on"], now["devices"], now["address"], now["problem"]), (True, [PHONE], None, None))
        self.assertIsNone(self.info("on")["password"])  # kept
        self.assertIn("The hotspot is off", self.ok("phone"))
        self.ok("start")
        said = self.ok("phone")
        self.assertIn("https://192.168.42.1:8443", said)
        self.assertIn("Mia's phone", said)
        self.assertNotIn(password, said)
        self.assertIn("twinfi enable", self.info()["problem"] or "")
        self.ok("phone", "off")
        self.assertEqual((self.info()["on"], self.info()["devices"]), (False, [PHONE]))

    def test_what_it_says_while_it_is_off(self) -> None:
        self.assertIn("can't control", self.ok("phone"))
        self.assertIn("The page is off", self.ok("phone", "add", PHONE))
        self.assertEqual(self.twinfi("phone", "remove", "no such phone")[0], 2)
        self.assertIn("it is off", self.ok("phone", "password", "--password-stdin", stdin="my own words\n"))
        self.assertFalse(self.info()["on"])
        self.ok("phone", "remove", PHONE)
        code, _, error = self.twinfi("phone", "on")
        self.assertEqual(code, 2)
        self.assertIn("Which phone", error)

    def test_json_without_an_action(self) -> None:
        self.assertEqual(self._json(PhoneJson, "phone", "--json"), self.info())
        self.assertEqual(self._json(PhoneJson, "phone", "--json", "show"), self.info())

    def test_where_networkmanager_chooses_the_address(self) -> None:
        self.ok("phone", "on", PHONE)
        self.ok("start", "--method", "nmcli")
        self.update_world(addrs=["10.42.0.1/24"])
        self.assertEqual(self.info()["address"], "https://10.42.0.1:8443")
        self.update_world(addrs=[])
        said = self.ok("phone")
        self.assertNotIn("The hotspot is off", said)
        self.assertIn("no address yet", said)
        self.assertEqual(self.twinfi("phone", "serve")[0], 1)
        self.assertIn("no address yet", self.info()["problem"] or "")

    def test_phones_and_passwords(self) -> None:
        self.ok("phone", "on", PHONE, "--password-stdin", stdin="my own words\n")
        self.assertTrue(phone.is_password("my own words"))
        self.assertIn("may control", self.ok("phone", "add", "11:22:33:44:55:66"))
        self.assertEqual(self.info()["devices"], [PHONE, "11:22:33:44:55:66"])
        self.assertIn("any more", self.ok("phone", "remove", PHONE))
        self.assertIn("couldn't", self.ok("phone", "remove", PHONE))
        self.assertTrue(self.info()["on"])
        self.ok("phone", "remove", "11:22:33:44:55:66")
        self.assertFalse(self.info()["on"])  # no one is left
        new = self.info("password")["password"]
        self.assertTrue(phone.is_password(new or ""))
        self.assertEqual(self.twinfi("phone", "password", "--password-stdin", stdin="short\n")[0], 2)
        with mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(self.twinfi("phone", "off")[0], 4)

    def test_it_says_why_it_cannot_run(self) -> None:
        self.assertEqual(self.twinfi("phone", "serve")[0], 1)  # no hotspot
        self.ok("phone", "on", PHONE)
        self.ok("start")
        with (
            mock.patch.object(phone, "ensure_certificate"),
            mock.patch.object(phoneweb, "listen", side_effect=OSError(98, "Address already in use")),
        ):
            self.assertEqual(self.twinfi("phone", "serve")[0], 1)
        self.assertEqual(self.info()["problem"], "Another program uses port 8443.")
        self.assertIn("can't be opened now. Another program", self.ok("phone"))

    def test_its_firewall_rule_goes_with_the_hotspot(self) -> None:
        self.ok("start")
        before = list(self.world["iptables"])
        phoneport.open_port("wlo1_ap", 8443)
        phoneport.open_port("wlo1_ap", 8443)  # one that was killed left it
        self.assertEqual(len(self.world["iptables"]), len(before) + 1)
        phoneport.close_port()
        self.assertEqual(self.world["iptables"], before)
        phoneport.open_port("wlo1_ap", 8443)
        self.ok("stop")
        self.assertEqual(self.world["iptables"], [])
        self.assertFalse(paths.PHONE_PORT_SHARED.exists())

    def test_what_the_page_shows_is_what_status_shows(self) -> None:
        self.ok("start")
        self.ok("guest", "on", "Visitors")
        self.update_world(stations=[{"mac": PHONE}])
        self.ok("clients", "name", PHONE, "Mia's phone")
        answer = json.dumps(phoneacts.overview(PHONE))
        self.assertIn("Mia's phone", answer)
        self.assertIn("Visitors", answer)
        code = phone._guest_code()
        self.assertEqual(code["ssid"], "Visitors")
        self.assertIsNotNone(hotspot.current())

    def test_what_the_page_sets_is_set(self) -> None:
        """Through the real commands, and shown again."""
        self.ok("start")
        self.update_world(stations=[{"mac": PHONE}])
        phone.save(on=True, devices=[PHONE])
        phone.set_password("my own words")

        def run_twinfi(argv: Sequence[str]) -> shell.Result:
            return shell.Result(list(argv), *self.twinfi(*argv))

        desk = phone.Desk(run_twinfi, lambda _argv: None)
        token = desk.answer({"op": "login", "mac": PHONE, "password": "my own words"})["token"]

        def ask(op: str, **more: object) -> Dict[str, object]:
            answer = desk.answer({"op": op, "mac": PHONE, "token": token, **more})
            self.assertNotIn("error", answer)
            return answer

        def mine() -> Dict[str, object]:
            return cast(List[Dict[str, object]], ask("status")["devices"])[0]

        for action, value, key, shown in (
            ("name", "Mia's phone", "named", "Mia's phone"),
            ("limit", "8000", "limit_kbps", 8000),
            ("cap", "1500", "cap_mb", 1500),
            ("cap", "0", "cap_mb", 0),
            ("screentime", "90", "screen_time", 90),
            ("block_site", "tiktok", "sites", [{"site": "tiktok", "title": "TikTok"}]),
            ("unblock_site", "tiktok", "sites", []),
            ("screentime", "", "screen_time", None),
            ("cap", "", "cap_mb", None),
            ("limit", "", "limit_kbps", None),
            ("name", "", "named", ""),
        ):
            with self.subTest(action=action, value=value):
                ask("act", device=PHONE, action=action, value=value)
                self.assertEqual(mine()[key], shown)
        ask("act", action="block_site", value="example.com")
        self.assertEqual(ask("status")["sites"], [{"site": "example.com", "title": "example.com"}])
        ask("guest_on")
        self.assertTrue(ask("status")["guest"])
        ask("act", action="guest_off")
        self.assertIsNone(ask("status")["guest"])
        self.assertEqual(ask("usage")["devices"], [])
        self.assertIn("findings", ask("slow"))


# Logs in and asks for the status, as the page does. When it ends, so does what has its output as stdin.
CLIENT = """
import http.client, json, ssl, sys, time
port, password, result = int(sys.argv[1]), sys.argv[2], sys.argv[3]
context = ssl.create_default_context(); context.check_hostname = False; context.verify_mode = ssl.CERT_NONE
def ask(op, body, cookie=""):
    for _ in range(100):
        try:
            c = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
            c.request("POST", "/api/" + op, json.dumps(body), {
                "Origin": f"https://127.0.0.1:{port}", "Content-Type": "application/json", "Cookie": cookie})
            r = c.getresponse()
            return r.status, (r.getheader("Set-Cookie") or "").split(";")[0], json.loads(r.read())
        except OSError:
            time.sleep(0.1)
wrong = ask("login", {"password": "wrong"})[0]
_, cookie, _ = ask("login", {"password": password})
json.dump([wrong, *ask("status", {}, cookie)], open(result, "w"))
"""


@unittest.skipUnless(os.geteuid() == 0, "binds to an interface, and gives up root's rights")
class TwoProcessesTests(FakeWorldTestCase):
    def test_a_phone_through_both(self) -> None:
        self.assertEqual(self.twinfi("phone", "on", PHONE, "--password-stdin", stdin="my own words\n")[0], 0)
        self.assertEqual(self.twinfi("start")[0], 0)
        st = hotspot.current()
        assert st is not None
        before = list(self.world["iptables"])
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        with mock.patch.dict(os.environ, {"TWINFI_PATH": ""}):  # the real openssl
            phone.ensure_certificate("127.0.0.1")
        result = self.root / "result"
        st.gateway, st.ap_interface = "127.0.0.1", "lo"
        client = subprocess.Popen(
            [sys.executable, "-I", "-c", CLIENT, str(port), "my own words", str(result)], stdout=subprocess.PIPE
        )
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        assert client.stdout is not None
        with (
            open(client.stdout.fileno(), closefd=False) as until,
            mock.patch("sys.stdin", until),
            mock.patch.object(hotspot, "current", return_value=st),
            mock.patch.object(phone, "ensure_certificate"),
            mock.patch.object(phoneweb, "PORT", port),
            mock.patch.object(phoneweb, "mac_of", return_value=PHONE),
            mock.patch("signal.signal"),
            mock.patch("os.dup2"),
        ):
            self.assertEqual(phone.serve("twinfi"), 0)
        client.stdout.close()
        wrong, status, _, answer = json.loads(result.read_text())
        self.assertEqual((wrong, status), (401, 200))
        self.assertEqual(answer["ssid"], st.ssid)
        self.assertEqual(self.world["iptables"], before)
        self.assertFalse(paths.PHONE_RUNNING.exists())
