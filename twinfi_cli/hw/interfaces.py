"""WiFi interfaces, their phys, live link state and the regulatory domain."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import List, Optional

from ..core import paths, shell
from ..schema import InterfaceJson


@dataclass
class WifiInterface:
    name: str
    mac: str
    phy: Optional[str]
    iftype: str
    state: str  # UP / DOWN
    connected_ssid: Optional[str]


def to_json(iface: WifiInterface) -> InterfaceJson:
    """The interface shape used by every ``--json`` output."""
    return {
        "name": iface.name,
        "mac": iface.mac,
        "phy": iface.phy,
        "type": iface.iftype,
        "state": iface.state,
        "connected_ssid": iface.connected_ssid,
    }


@dataclass
class StaLink:
    ssid: Optional[str]
    freq: int
    signal_dbm: Optional[int] = None  # how well this computer hears it


def _name(printed: str) -> str:
    r"""A network's name as iw prints it: anything but plain ASCII, and a "\", as \xNN."""
    raw = re.sub(rb"\\x([0-9a-f]{2})", lambda m: bytes([int(m[1], 16)]), printed.encode())
    return raw.decode(errors="replace")


def _operstate(name: str) -> str:
    try:
        return "UP" if (paths.SYSFS_NET / name / "operstate").read_text().strip() == "up" else "DOWN"
    except OSError:
        return "DOWN"


def parse_iw_dev(text: str) -> List[WifiInterface]:
    """Parse ``iw dev`` output into interfaces (without link state)."""
    ifaces: List[WifiInterface] = []
    phy: Optional[str] = None
    current: Optional[WifiInterface] = None
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^phy#\d+$", stripped):
            phy = "phy" + stripped[4:]
        elif stripped.startswith("Interface "):
            current = WifiInterface(stripped.split()[1], "unknown", phy, "unknown", "DOWN", None)
            ifaces.append(current)
        elif stripped.startswith("Unnamed/non-netdev interface"):
            current = None  # e.g. the P2P-device wdev; its lines belong to no interface
        elif current is not None:
            key, _, value = stripped.partition(" ")
            if key == "addr":
                current.mac = value
            elif key == "type":
                current.iftype = value
            elif key == "ssid":
                current.connected_ssid = _name(value)
    return ifaces


def list_wifi_interfaces() -> List[WifiInterface]:
    ifaces = parse_iw_dev(shell.out(["iw", "dev"]))
    for iface in ifaces:
        iface.state = _operstate(iface.name)
        if iface.iftype == "managed":
            link = sta_link(iface.name)
            iface.connected_ssid = link.ssid if link else None
        else:
            iface.connected_ssid = None  # an AP's own SSID isn't a connection
        # Prefer the stable phy name from sysfs (iw dev prints phy#N).
        iface.phy = phy_of(iface.name) or iface.phy
    return ifaces


def client_interfaces() -> List[WifiInterface]:
    """Interfaces that could act as the STA/base for a hotspot (excludes AP vifs)."""
    return [i for i in list_wifi_interfaces() if i.iftype in ("managed", "unknown")]


def phy_of(iface: str) -> Optional[str]:
    try:
        return (paths.SYSFS_NET / iface / "phy80211" / "name").read_text().strip() or None
    except OSError:
        return None


def parse_link(text: str) -> Optional[StaLink]:
    if not text.startswith("Connected"):
        return None
    freq = re.search(r"freq:\s*(\d+)", text)  # iw >= 6 prints "freq: 5180.0"
    ssid = re.search(r"SSID:\s*(.+)", text)
    if not freq:
        return None
    signal = re.search(r"signal:\s*(-\d+)", text)
    return StaLink(
        _name(ssid.group(1).strip()) if ssid else None, int(freq.group(1)), int(signal.group(1)) if signal else None
    )


def sta_link(iface: str) -> Optional[StaLink]:
    return parse_link(shell.out(["iw", "dev", iface, "link"]))


def permanent_mac(iface: str) -> str:
    """The card's own address, whatever one ``iface`` uses now; empty if it isn't known."""
    try:
        return (paths.SYSFS_NET / iface / "phy80211" / "macaddress").read_text().strip()
    except OSError:
        return ""


def parse_scan(text: str) -> List[StaLink]:
    """The networks in ``iw dev X scan``'s output; one that hides its name has an empty one."""
    found: List[StaLink] = []
    for line in text.splitlines():
        key, _, value = line.strip().partition(":")
        value = value.strip()
        if line.startswith("BSS "):
            found.append(StaLink("", 0))
        elif not found:
            continue
        elif key == "freq":
            mhz = re.match(r"\d+", value)  # iw >= 6 prints "5180.0"
            found[-1].freq = int(mhz.group()) if mhz else 0
        elif key == "signal":
            dbm = re.match(r"(-?\d+)(\.\d+)? dBm", value)  # some drivers only have a "60/100"
            found[-1].signal_dbm = int(dbm.group(1)) if dbm else None
        elif key == "SSID":
            found[-1].ssid = _name(value)
    return found


SCAN_SECONDS = 20.0


def scan(iface: str, *names: str) -> Optional[List[StaLink]]:
    """The networks around, also those called ``names`` if they hide it; None if the card can't look now."""
    result = shell.run(["iw", "dev", iface, "scan", "ssid", "", *names], timeout=SCAN_SECONDS)
    if "(-16)" in result.stderr:  # busy: someone else looks just now
        result = shell.run(["iw", "dev", iface, "scan", "dump"])
        return parse_scan(result.stdout) or None  # none at all: busy with the hotspot, rather
    return parse_scan(result.stdout) if result.ok else None


def wait_for_sta(iface: str, timeout: float, poll: float = 1.0) -> Optional[StaLink]:
    """Wait up to ``timeout`` seconds for the STA to associate."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        link = sta_link(iface)
        if link or time.monotonic() >= deadline:
            return link
        time.sleep(poll)


def parse_reg_country(text: str, phy: Optional[str] = None) -> Optional[str]:
    """Regulatory country for ``phy`` from ``iw reg get``, or None if only the world domain is known.

    Cards with a self-managed regulatory domain (Intel LAR, many MediaTek)
    report their real country in a ``phy#N (self-managed)`` section while the
    global domain stays ``00``; that section wins for its phy.
    """
    sections = {}
    current = "global"
    for line in text.splitlines():
        header = re.match(r"^(global|phy#\d+)", line)
        if header:
            current = header.group(1)
            continue
        country = re.match(r"^country\s+([A-Z0-9]{2}):", line)
        if country and current not in sections:
            sections[current] = country.group(1)

    candidates = []
    if phy and phy.startswith("phy"):
        candidates.append("phy#" + phy[3:])
    candidates.append("global")
    for key in candidates:
        code = sections.get(key)
        if code and code not in ("00", "99"):
            return code
    return None


def reg_country(phy: Optional[str] = None) -> Optional[str]:
    return parse_reg_country(shell.out(["iw", "reg", "get"]), phy)
