"""qr: a QR code a phone camera can scan to join the hotspot."""

from __future__ import annotations

from ..config import store
from ..core import output
from ..core.errors import TwinfiError
from ..schema import Join
from ..services import hotspot
from ..share import qr_text, wifi_share_string
from .args import Args


def cmd_qr(args: Args) -> int:
    hotspot.require_root("Showing the password")
    join = hotspot.join_details(store.load())
    if join is None:
        raise TwinfiError(
            "No password is set yet.",
            hints=["Start the hotspot once to generate one, or set it: sudo twinfi config --password-stdin"],
        )
    output.head("twinfi — Join with a phone")
    show_code(join)
    if join["restart_needed"]:
        output.warn("This is the running network; the saved settings apply when you next start the hotspot.")
    output.blank()
    return 0


def show_code(join: Join) -> None:
    """The QR code a phone joins with, the network's name and the password (root)."""
    payload = wifi_share_string(join["ssid"], join["password"], join["hidden"])
    code = qr_text(payload)
    if code is None:
        output.warn("Install python-qrcode (Arch) or python3-qrcode (Debian/Ubuntu) to show a QR code.")
        output.reveal_secret("QR payload", payload)
    else:
        output.reveal_document(code.rstrip("\n"))  # the code encodes the password
        output.info("Point a phone camera at the code to join.")
    output.info(f"Network: {join['ssid']}{' (hidden)' if join['hidden'] else ''}")
    output.reveal_secret("Password", join["password"])
