"""Sharing the hotspot: the ``WIFI:`` text phone cameras read, and its QR code.

The CLI prints the code (``twinfi qr``) and the app draws it (*Share*); both
build it here. The ``qrcode`` module is optional: without it there is no code.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    from qrcode import QRCode

_SPECIAL = ("\\", ";", ",", ":", '"')  # backslash first, so added escapes aren't escaped again


def escape_wifi_field(value: str) -> str:
    for ch in _SPECIAL:
        value = value.replace(ch, "\\" + ch)
    return value


def wifi_share_string(ssid: str, password: str, hidden: bool = False) -> str:
    """The ``WIFI:`` payload phone cameras understand (``H:true`` for hidden networks); "" without both."""
    if not ssid or not password:
        return ""
    tail = "H:true;" if hidden else ""
    return f"WIFI:T:WPA;S:{escape_wifi_field(ssid)};P:{escape_wifi_field(password)};{tail};"


def _code(payload: str, border: int) -> Optional[QRCode]:
    try:
        import qrcode
    except ImportError:
        return None
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=border)
    code.add_data(payload)
    code.make(fit=True)
    return code


def qr_matrix(payload: str, border: int = 2) -> Optional[List[List[bool]]]:
    """The code's modules, row by row, border included (True: dark); None without qrcode."""
    code = _code(payload, border)
    return code.get_matrix() if code else None


def qr_text(payload: str) -> Optional[str]:
    """The code as terminal text; None without qrcode."""
    code = _code(payload, border=2)
    if code is None:
        return None
    buf = io.StringIO()
    # Inverted: dark modules print as spaces, which reads correctly on dark terminals.
    code.print_ascii(out=buf, invert=True)
    return buf.getvalue()
