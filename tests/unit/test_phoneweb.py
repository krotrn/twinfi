"""The page for phones, from the network's side: real TLS connections to the real server."""

from __future__ import annotations

import errno
import http.client
import json
import os
import socket
import ssl
import threading
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from tests.support import isolate_paths
from twinfi_cli.net import phoneweb
from twinfi_cli.services import phone

PHONE = "aa:bb:cc:dd:ee:ff"


class WebTests(unittest.TestCase):
    certificate: str

    def setUp(self) -> None:
        isolate_paths(self)
        phone.ensure_certificate("127.0.0.1")
        self.asked: List[Dict[str, object]] = []
        self.answers: Dict[str, Dict[str, object]] = {"knock": {"ok": True}}
        self.mac: Optional[str] = PHONE
        listener = socket.create_server(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        self.host = f"127.0.0.1:{self.port}"
        self.server = phoneweb.PhoneServer(listener, phone.tls_context(), self.answer, lambda _ip: self.mac)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def answer(self, asked: Mapping[str, object]) -> Dict[str, object]:
        self.asked.append(dict(asked))
        return dict(self.answers.get(str(asked["op"]), {"message": "ok"}))

    def request(
        self, method: str, path: str, body: Optional[object] = None, headers: Optional[Dict[str, Optional[str]]] = None
    ) -> Tuple[http.client.HTTPResponse, bytes]:
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, context=context, timeout=5)
        self.addCleanup(connection.close)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        given: Dict[str, Optional[str]] = {"Host": self.host}
        if method == "POST":
            given.update({"Origin": f"https://{self.host}", "Content-Type": "application/json"})
        given.update(headers or {})
        connection.request(method, path, raw, {name: value for name, value in given.items() if value is not None})
        response = connection.getresponse()
        return response, response.read()

    def asked_for(self, op: str) -> List[Dict[str, object]]:
        return [asked for asked in self.asked if asked["op"] == op]

    def test_the_page(self) -> None:
        for path, kind in (
            ("/", "text/html"),
            ("/phone.js", "text/javascript"),
            ("/phone-more.js", "text/javascript"),
            ("/phone.css", "text/css"),
        ):
            with self.subTest(path):
                response, body = self.request("GET", path)
                self.assertEqual(response.status, 200)
                self.assertTrue(body)
                self.assertTrue((response.getheader("Content-Type") or "").startswith(kind))
                policy = response.getheader("Content-Security-Policy") or ""
                self.assertIn("default-src 'none'", policy)
                self.assertNotIn("unsafe", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertNotIn("Python", str(response.getheaders()))
        page = self.request("GET", "/")[1].decode()
        self.assertNotRegex(page, r"<script(?! src)|<style|\son\w+=|https?://")  # all of it from this computer
        self.assertEqual(self.request("GET", "/../../etc/passwd")[0].status, 404)

    def test_logging_in_gives_a_cookie_that_scripts_and_other_sites_cannot_use(self) -> None:
        self.answers["login"] = {"token": "s3cret"}
        response, body = self.request("POST", "/api/login", {"password": "x"})
        cookie = response.getheader("Set-Cookie") or ""
        self.assertTrue(cookie.startswith("__Host-twinfi=s3cret;"))
        for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(part, cookie)
        self.assertNotIn(b"s3cret", body)
        self.request("POST", "/api/status", {}, {"Cookie": "a=b; __Host-twinfi=s3cret"})
        self.assertEqual(self.asked[-1], {"op": "status", "mac": PHONE, "token": "s3cret"})
        response, _ = self.request("POST", "/api/logout", {})
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie") or "")

    def test_a_phone_cannot_say_it_is_another(self) -> None:
        self.request("POST", "/api/act", {"mac": "11:22:33:44:55:66", "op": "login", "token": "t", "action": "pause"})
        self.assertEqual(self.asked[-1], {"op": "act", "mac": PHONE, "token": "", "action": "pause"})

    def test_other_sites_in_the_phones_browser(self) -> None:
        """Forged requests, and names that lead here (DNS rebinding)."""
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": None},
            {"Content-Type": "text/plain"},
            {"Content-Type": None},
            {"Host": "evil.example"},
            {"Host": f"evil.example:{self.port}", "Origin": f"https://evil.example:{self.port}"},
        ):
            with self.subTest(headers):
                given: Dict[str, Optional[str]] = dict(headers)
                self.assertIn(self.request("POST", "/api/act", {}, given)[0].status, (400, 403))
        self.assertEqual(self.request("GET", "/", headers={"Host": "evil.example"})[0].status, 400)
        self.assertEqual(self.request("GET", "/api/status")[0].status, 404)
        self.assertEqual(self.asked_for("act"), [])

    def test_odd_requests(self) -> None:
        for body in (b"", b"{", b"[]", b"5", b"\xff\xfe", b"[" * 3000):
            with self.subTest(body[:5]):
                self.assertEqual(self.request("POST", "/api/login", body)[0].status, 400)
        self.assertEqual(self.request("POST", "/api/login", b"x" * 9000)[0].status, 413)
        self.assertEqual(self.request("POST", "/api/login", None, {"Content-Length": "-5"})[0].status, 400)
        self.assertEqual(self.request("POST", "/api/none", {})[0].status, 404)
        self.assertGreaterEqual(self.request("PUT", "/", {})[0].status, 400)
        self.assertEqual(self.asked_for("login"), [])

    def test_only_what_a_page_would_send_goes_on(self) -> None:
        """What it passes on has to stay short: the other side ends if it isn't."""
        for cookie in ("x" * 65000, "é" * 5000):
            headers: Dict[str, Optional[str]] = {"Cookie": f"__Host-twinfi={cookie}".encode().decode("latin-1")}
            self.assertEqual(self.request("POST", "/api/status", {}, headers)[0].status, 200)
            self.assertEqual(self.asked[-1]["token"], "")
        self.request("POST", "/api/act", {"action": ["pause"], "device": {"a": 1}, "password": 5})
        self.assertEqual(self.asked[-1], {"op": "act", "mac": PHONE, "token": ""})
        self.request("POST", "/api/login", ('{"password": "' + "é" * 4000 + '"}').encode())
        self.assertLess(len(json.dumps(self.asked[-1])), 65536)

    def test_the_longest_password_fits(self) -> None:
        self.assertIn('maxlength="64"', self.request("GET", "/")[1].decode())  # 64: a raw WPA key

    def test_refusals_keep_their_code(self) -> None:
        self.answers["status"] = {"error": "Log in.", "code": 401}
        response, body = self.request("POST", "/api/status", {})
        self.assertEqual((response.status, json.loads(body)), (401, {"error": "Log in."}))

    def test_devices_that_may_not_use_it_get_no_answer(self) -> None:
        """Not even a page that says that there is one."""
        self.answers["knock"] = {"error": "no", "code": 403}
        with self.assertRaises((ssl.SSLError, ConnectionError, http.client.HTTPException)):
            self.request("GET", "/")
        self.mac = None  # it isn't on the hotspot
        self.answers["knock"] = {"ok": True}
        with self.assertRaises((ssl.SSLError, ConnectionError, http.client.HTTPException)):
            self.request("GET", "/")

    def test_an_address_typed_without_https(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/x")
        response = connection.getresponse()
        self.assertEqual((response.status, response.getheader("Location")), (301, f"https://{self.host}/"))

    def test_connections_that_say_nothing_do_not_fill_it(self) -> None:
        with mock.patch.object(phoneweb, "PATIENCE", 0.3):
            idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(phoneweb.CONNECTIONS + 5)]
            for connection in idle:
                self.addCleanup(connection.close)
            for _ in range(40):
                try:
                    self.assertEqual(self.request("GET", "/")[0].status, 200)
                    return
                except (ssl.SSLError, ConnectionError, http.client.HTTPException):
                    threading.Event().wait(0.1)
        self.fail("idle connections keep a phone out")

    def test_a_cookie_that_is_none(self) -> None:
        for cookie in ("a[b]=c; =;", "twinfi=" + "x" * 5000):
            self.request("POST", "/api/status", {}, {"Cookie": cookie})
        self.assertEqual([asked["token"] for asked in self.asked_for("status")], ["", ""])

    def test_old_tls_is_refused(self) -> None:
        self.assertGreaterEqual(phone.tls_context().minimum_version, ssl.TLSVersion.TLSv1_2)


class NeighbourTests(unittest.TestCase):
    def test_the_mac_the_kernel_knows(self) -> None:
        text = (
            "IP address       HW type     Flags       HW address            Mask     Device\n"
            "192.168.42.7     0x1         0x2         AA:bb:cc:dd:ee:ff     *        wlan0_ap\n"
            "192.168.42.8     0x1         0x0         00:00:00:00:00:00     *        wlan0_ap\n"
            "192.168.42.9     0x1         0x2         aa:bb:cc:dd:ee:09     *        eth0\n"
        )
        root = isolate_paths(self)
        with mock.patch("twinfi_cli.core.paths.PROC_NET", root):
            self.assertIsNone(phoneweb.mac_of("192.168.42.7", "wlan0_ap"))
            (root / "arp").write_text(text)
            self.assertEqual(phoneweb.mac_of("192.168.42.7", "wlan0_ap"), PHONE)
            for ip in ("192.168.42.8", "192.168.42.9", "192.168.42.70", ""):
                self.assertIsNone(phoneweb.mac_of(ip, "wlan0_ap"))


@unittest.skipUnless(os.geteuid() == 0, "binds to an interface")
class ListenTests(unittest.TestCase):
    def test_a_port_that_is_taken(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as taken:
            port = taken.getsockname()[1]
            with mock.patch.object(phoneweb, "PORT", port), self.assertRaises(OSError) as raised:
                phoneweb.listen("127.0.0.1", "lo")
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        with mock.patch.object(phoneweb, "PORT", port), phoneweb.listen("127.0.0.1", "lo") as listener:
            self.assertEqual(listener.getsockname(), ("127.0.0.1", port))


@unittest.skipUnless(os.geteuid() == 0, "needs root")
class PrivilegeTests(unittest.TestCase):
    def test_the_part_phones_talk_to_is_no_one(self) -> None:
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                phoneweb.drop_privileges()
                left = [*os.getresuid(), *os.getresgid(), *os.getgroups()]
                try:
                    os.setuid(0)
                    left.append(0)
                except PermissionError:
                    pass  # as it should be: what was root can't be root again
                status = Path("/proc/self/status").read_text()
                os.write(writer, json.dumps([left, "NoNewPrivs:\t1" in status]).encode())
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
        left, no_new = json.loads(os.read(reader, 1000))
        os.close(reader)
        os.close(writer)
        self.assertNotIn(0, left)
        self.assertTrue(no_new)
