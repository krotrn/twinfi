"""What the radio offers an access point on each band, from ``iw phy info``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

from ..schema import BandJson

_BAND_RE = re.compile(r"^\s*Band (\d+):", re.MULTILINE)
_HE_RE = re.compile(r"^\s*HE Iftypes:(.*)$", re.MULTILINE)
_NAMES = {"1": "bg", "2": "a"}  # nl80211's band numbers; no AP mode on the others


@dataclass(frozen=True)
class BandCapability:
    ht40: bool = False  # 40 MHz channels
    short_gi: Tuple[int, ...] = ()  # channel widths (MHz) with the short guard interval
    vht: bool = False  # Wi-Fi 5, which always includes 80 MHz
    he: bool = False  # Wi-Fi 6 as an access point (cards often have it only as a client)
    he80: bool = False  # ...also on 40 and 80 MHz channels

    def to_dict(self) -> BandJson:
        return {"ht40": self.ht40, "short_gi": list(self.short_gi), "vht": self.vht, "he": self.he, "he80": self.he80}


def _ap_he_section(band_text: str) -> str:
    """The Wi-Fi 6 capabilities that apply to AP mode, '' if there are none."""
    headers = list(_HE_RE.finditer(band_text))
    for i, header in enumerate(headers):
        if "AP" in [t.strip() for t in header.group(1).split(",")]:
            end = headers[i + 1].start() if i + 1 < len(headers) else len(band_text)
            return band_text[header.start() : end]
    return ""


def _parse_band(text: str) -> BandCapability:
    short_gi: List[int] = []
    for width, marker in ((20, "RX HT20 SGI"), (40, "RX HT40 SGI"), (80, "short GI (80 MHz)")):
        if marker in text:
            short_gi.append(width)
    he = _ap_he_section(text)
    return BandCapability(
        ht40="HT20/HT40" in text,
        short_gi=tuple(short_gi),
        vht="VHT Capabilities" in text,
        he=bool(he),
        he80="HE40/HE80/5GHz" in he,
    )


def parse(iw_text: str) -> Dict[str, BandCapability]:
    """Capabilities by band name (``bg``, ``a``)."""
    headers = list(_BAND_RE.finditer(iw_text))
    found = {}
    for i, header in enumerate(headers):
        name = _NAMES.get(header.group(1))
        if name:
            end = headers[i + 1].start() if i + 1 < len(headers) else len(iw_text)
            found[name] = _parse_band(iw_text[header.end() : end])
    return found
