"""The fake internet's web server, for the runtime tests (setup.sh runs it).

``GET /ip`` answers with the address the request came from, so a test can see
whether the hotspot's NAT replaced a device's address. ``GET /blob/<bytes>``
sends that many bytes, for speed limits. IPv4 and IPv6 on one socket.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHUNK = b"\0" * 65536


def client_address(host: str) -> str:
    """``host`` as the client used it: IPv4 clients of a dual-stack socket show as ::ffff:a.b.c.d."""
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/ip":
            self._reply(client_address(str(self.client_address[0])).encode() + b"\n")
        elif self.path.startswith("/blob/") and self.path[6:].isdigit():
            self._blob(int(self.path[6:]))
        else:
            self.send_error(404)

    def _reply(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _blob(self, size: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        left = size
        while left > 0:
            chunk = CHUNK[: min(left, len(CHUNK))]
            self.wfile.write(chunk)
            left -= len(chunk)


class DualStackServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main() -> None:
    servers = [DualStackServer(("::", int(port)), Handler) for port in sys.argv[1:] or ["8080"]]
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
