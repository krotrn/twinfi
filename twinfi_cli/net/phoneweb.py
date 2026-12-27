"""The web server phones talk to. It runs as no one, and decides nothing.

Anyone on the hotspot can send it anything, so it has no right to do anything itself: it passes
what a phone asks, with the MAC address the kernel knows it by, to a process that has
(:mod:`twinfi_cli.services.phone`) and that checks every request. What is kept here is what only
the web side sees: TLS, requests forged by other web sites, connections that never end.
"""

from __future__ import annotations

import ctypes
import json
import os
import pwd
import resource
import socket
import socketserver
import ssl
import threading
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional, Tuple

from ..core import paths

PORT = 8443
PATIENCE = 10.0  # seconds without a word from a phone
CONNECTIONS = 32  # at once
MAX_REQUEST = 8192
_LONGEST_TOKEN = 64  # they have 43 characters
_MAX_IGNORED = 65536  # of a request that is refused
OPERATIONS = ("login", "logout", "status", "act", "join", "guest", "guest_on", "power", "usage", "slow")
_PASSED_ON = ("password", "action", "device", "value")  # of what a phone sends
_COOKIE = "__Host-twinfi"  # browsers let only this address set it, and only over TLS
_DATA = Path(__file__).resolve().parent.parent / "data"
_FILES = {
    "/": ("phone.html", "text/html; charset=utf-8"),
    "/phone.js": ("phone.js", "text/javascript; charset=utf-8"),
    "/phone-more.js": ("phone-more.js", "text/javascript; charset=utf-8"),
    "/phone.css": ("phone.css", "text/css; charset=utf-8"),
}
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}
_TLS_HANDSHAKE = b"\x16"
_PR_SET_NO_NEW_PRIVS = 38

Answer = Callable[[Mapping[str, object]], Dict[str, object]]


def listen(address: str, interface: str) -> socket.socket:
    """The socket phones connect to: on the hotspot's interface alone, not from this computer's other
    networks, whatever address they send to (root)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        listener.bind((address, PORT))
        listener.listen(16)
    except OSError:
        listener.close()
        raise
    return listener


def mac_of(ip: str, interface: str) -> Optional[str]:
    """The MAC address the kernel answers ``ip`` at."""
    try:
        lines = Path(paths.PROC_NET, "arp").read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return None
    for fields in map(str.split, lines):
        if len(fields) == 6 and fields[0] == ip and fields[5] == interface and int(fields[2], 16) & 2:  # complete
            return fields[3].lower()
    return None


def drop_privileges() -> None:
    """Become a user with no rights, for good."""
    nobody = pwd.getpwnam("nobody")
    os.setgroups([])
    os.setresgid(nobody.pw_gid, nobody.pw_gid, nobody.pw_gid)
    os.setresuid(nobody.pw_uid, nobody.pw_uid, nobody.pw_uid)
    if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class PhoneServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Serves the page on ``listener``. ``answer`` decides; ``find_mac`` tells a phone by its address."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        listener: socket.socket,
        tls: ssl.SSLContext,
        answer: Answer,
        find_mac: Callable[[str], Optional[str]],
    ) -> None:
        address, port = listener.getsockname()[:2]
        super().__init__((address, port), socketserver.BaseRequestHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = listener
        self.name = f"{address}:{port}"
        self.answer = answer
        self.files = {path: ((_DATA / name).read_bytes(), kind) for path, (name, kind) in _FILES.items()}
        self._tls = tls
        self._find_mac = find_mac
        self._room = threading.BoundedSemaphore(CONNECTIONS)

    def process_request(self, request: object, client_address: object) -> None:
        assert isinstance(request, socket.socket)
        if not self._room.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except RuntimeError:  # no more threads
            self._room.release()
            request.close()

    def process_request_thread(self, request: object, client_address: object) -> None:
        assert isinstance(request, socket.socket) and isinstance(client_address, tuple)
        try:
            self._serve(request, client_address)
        except (OSError, ValueError):
            pass  # it went away, or doesn't speak TLS: nothing to tell
        finally:
            request.close()
            self._room.release()

    def _serve(self, connection: socket.socket, client: Tuple[str, int]) -> None:
        connection.settimeout(PATIENCE)
        mac = self._find_mac(client[0])
        if mac is None or "error" in self.answer({"op": "knock", "mac": mac}):
            return
        if connection.recv(1, socket.MSG_PEEK) != _TLS_HANDSHAKE:
            connection.sendall(
                f"HTTP/1.1 301 Moved\r\nLocation: https://{self.name}/\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            connection.recv(MAX_REQUEST)  # closing with something unread would take the answer back
            return
        with self._tls.wrap_socket(connection, server_side=True) as secured:
            _Handler(secured, client, self, mac)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    page: PhoneServer
    mac: str
    _body_read = False

    def __init__(self, request: socket.socket, client: Tuple[str, int], server: PhoneServer, mac: str) -> None:
        self.mac = mac
        self.page = server
        super().__init__(request, client, server)

    def version_string(self) -> str:
        return "twinfi"

    def log_message(self, format: str, *args: object) -> None:
        """Nothing: anyone could fill the journal."""

    def do_GET(self) -> None:
        if not self._is_for_us():
            return
        found = self.page.files.get(self.path)
        if found is None:
            self._refuse(HTTPStatus.NOT_FOUND)
            return
        body, kind = found
        self._send(HTTPStatus.OK, body, kind)

    def do_POST(self) -> None:
        self._body_read = False
        if not self._is_for_us() or not self._is_from_our_page():
            return
        operation = self.path[len("/api/") :] if self.path.startswith("/api/") else ""
        if operation not in OPERATIONS:
            self._refuse(HTTPStatus.NOT_FOUND)
            return
        sent = self._body()
        if sent is None:
            return
        asked = {key: sent[key] for key in _PASSED_ON if isinstance(sent.get(key), str)}
        answer = self.page.answer({**asked, "op": operation, "mac": self.mac, "token": self._token()})
        code = answer.pop("code", 200)
        cookie = None
        if operation == "login" and "token" in answer:
            cookie = f"{_COOKIE}={answer.pop('token')}"
        elif operation == "logout":
            cookie = f"{_COOKIE}=; Max-Age=0"
        status = HTTPStatus(code) if isinstance(code, int) else HTTPStatus.INTERNAL_SERVER_ERROR
        self._send(status, json.dumps(answer).encode(), "application/json", cookie)

    def _is_for_us(self) -> bool:
        """A name of someone else's that leads here is a trick to get at the page (DNS rebinding)."""
        if self.headers.get("Host") == self.page.name:
            return True
        self._refuse(HTTPStatus.BAD_REQUEST)
        return False

    def _is_from_our_page(self) -> bool:
        """Browsers say which site a request is from; other sites can't send JSON without asking first."""
        kind = (self.headers.get("Content-Type") or "").partition(";")[0].strip().lower()
        if self.headers.get("Origin") == f"https://{self.page.name}" and kind == "application/json":
            return True
        self._refuse(HTTPStatus.FORBIDDEN)
        return False

    def _body(self) -> Optional[Dict[str, object]]:
        length = self.headers.get("Content-Length") or ""
        if not (length.isascii() and length.isdigit()):
            self._refuse(HTTPStatus.BAD_REQUEST)
            return None
        if len(length) > 9 or int(length) > MAX_REQUEST:
            self._refuse(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return None
        self._body_read = True
        try:
            sent: object = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            sent = None
        if not isinstance(sent, dict):
            self._refuse(HTTPStatus.BAD_REQUEST)
            return None
        return sent

    def _token(self) -> str:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "").get(_COOKIE)
        except CookieError:
            return ""
        return cookie.value if cookie is not None and len(cookie.value) <= _LONGEST_TOKEN else ""

    def _refuse(self, status: HTTPStatus) -> None:
        """Close the connection too; what is still unread of the request would take the answer back."""
        self.close_connection = True
        length = self.headers.get("Content-Length") or ""
        if not self._body_read and length.isascii() and length.isdigit() and int(length[:9]) <= _MAX_IGNORED:
            self.rfile.read(int(length))
        self._send(status, json.dumps({"error": status.phrase}).encode(), "application/json")

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        self._refuse(HTTPStatus(code))

    def _send(self, status: HTTPStatus, body: bytes, kind: str, cookie: Optional[str] = None) -> None:
        self.send_response(status)
        for name, value in _HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        if cookie is not None:
            self.send_header("Set-Cookie", f"{cookie}; Path=/; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)
