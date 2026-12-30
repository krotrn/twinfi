"""What a given WiFi interface's radio can do."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..core import paths, shell
from ..schema import CapabilityJson
from . import bands as band_info
from . import combinations as combos
from .interfaces import phy_of


@dataclass
class HardwareCapability:
    interface: str
    phy: Optional[str]
    supports_ap: bool
    supports_sta: bool
    ap_sta: bool  # AP and STA can run at the same time (on virtual interfaces)
    same_channel_required: bool  # ...but the AP has to use the STA's channel
    max_channels: int
    supported_modes: List[str] = field(default_factory=list)
    combinations: List[str] = field(default_factory=list)
    driver: str = ""
    chipset: str = ""
    ap_frequencies: List[int] = field(default_factory=list)  # MHz where an AP may be started
    p2p_go_own_channel: bool = False  # a Wi-Fi Direct group can use another channel than the STA
    bands: Dict[str, band_info.BandCapability] = field(default_factory=dict)  # by band: "bg", "a"
    guest_network: bool = False  # a second AP next to those two
    two_stations: bool = False  # two STAs at the same time (NetworkManager needs that; see net/nm.py)

    def to_dict(self) -> CapabilityJson:
        return {
            "interface": self.interface,
            "phy": self.phy,
            "supports_ap": self.supports_ap,
            "supports_sta": self.supports_sta,
            "ap_sta": self.ap_sta,
            "guest_network": self.guest_network,
            "two_stations": self.two_stations,
            "same_channel_required": self.same_channel_required,
            "max_channels": self.max_channels,
            "supported_modes": list(self.supported_modes),
            "combinations": list(self.combinations),
            "driver": self.driver,
            "chipset": self.chipset,
            "ap_frequencies": list(self.ap_frequencies),
            "p2p_go_own_channel": self.p2p_go_own_channel,
            "bands": {name: band.to_dict() for name, band in self.bands.items()},
        }


def from_iw_text(iface: str, phy: Optional[str], iw_text: str) -> HardwareCapability:
    """Build a capability report from ``iw phy info`` text (pure, testable)."""
    modes = combos.parse_supported_modes(iw_text)
    parsed = combos.parse_combinations(iw_text)
    support = combos.evaluate(parsed)
    return HardwareCapability(
        interface=iface,
        phy=phy,
        supports_ap="AP" in modes,
        supports_sta="managed" in modes,
        ap_sta=support.supported and "AP" in modes,
        same_channel_required=support.same_channel_required,
        max_channels=support.combination.channels if support.combination else 1,
        supported_modes=modes,
        combinations=[c.raw for c in parsed],
        ap_frequencies=combos.parse_ap_frequencies(iw_text),
        p2p_go_own_channel="P2P-GO" in modes and "managed" in modes and combos.go_own_channel(parsed),
        bands=band_info.parse(iw_text),
        guest_network="AP" in modes and any(c.allows({"managed": 1, "AP": 2}) for c in parsed),
        two_stations=any(c.allows({"managed": 2}) for c in parsed),
    )


def _driver(iface: str) -> str:
    link = str(paths.SYSFS_NET / iface / "device" / "driver")
    return os.path.basename(os.readlink(link)) if os.path.islink(link) else ""


def _chipset(iface: str) -> str:
    """Human-readable chipset name for *this* interface's device (PCI or USB)."""
    device = paths.SYSFS_NET / iface / "device"
    try:
        real = device.resolve(strict=True)
    except OSError:
        return ""
    if (real / "vendor").exists() and (real / "class").exists():  # PCI
        line = shell.out(["lspci", "-s", real.name])
        return line.split(": ", 1)[1] if ": " in line else line
    for candidate in (real, real.parent):  # USB interface -> USB device
        try:
            vid = (candidate / "idVendor").read_text().strip()
            pid = (candidate / "idProduct").read_text().strip()
        except OSError:
            continue
        line = shell.out(["lsusb", "-d", f"{vid}:{pid}"])
        return line.split(f"{vid}:{pid}", 1)[-1].strip() if line else f"USB {vid}:{pid}"
    return ""


def probe(iface: str) -> HardwareCapability:
    phy = phy_of(iface)
    # Scope to this phy so a second radio (USB dongle) can't leak its capabilities.
    iw_text = (phy and shell.out(["iw", "phy", phy, "info"])) or shell.out(["iw", "list"])
    cap = from_iw_text(iface, phy, iw_text)
    cap.driver = _driver(iface)
    cap.chipset = _chipset(iface)
    return cap
