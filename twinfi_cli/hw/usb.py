"""USB WiFi adapters: a curated chipset database and a sysfs scanner.

To add a chipset, append a :class:`UsbChipset` to ``USB_CHIPSET_DB`` with the
USB vendor/product IDs of adapters known to use it. Only chipsets with
in-kernel drivers that support AP+STA belong here.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..core import paths, shell

# ── USB WiFi chipset database ──────────────────────────────────────────────────


@dataclass
class UsbChipset:
    chipset: str
    driver: str
    ap_sta: bool
    min_kernel: str
    wifi_gen: str
    vid_pids: List[Tuple[str, str]]
    buy_search: str
    notes: str


USB_CHIPSET_DB: List[UsbChipset] = [
    UsbChipset(
        chipset="mt7921au",
        driver="mt7921u",
        ap_sta=True,
        min_kernel="5.19",
        wifi_gen="WiFi 6",
        vid_pids=[
            ("0e8d", "7961"),
            ("3574", "6211"),
            ("13b1", "0045"),
            ("0846", "9060"),
            ("2357", "0138"),
        ],
        buy_search="mt7921au USB WiFi Linux",
        notes=(
            "Best overall choice. Avoid adapters with Bluetooth enabled (causes USB3 interference). "
            "Kernel 6.6+ recommended."
        ),
    ),
    UsbChipset(
        chipset="mt7925u",
        driver="mt7925u",
        ap_sta=True,
        min_kernel="6.7",
        wifi_gen="WiFi 7",
        vid_pids=[
            ("0846", "9100"),
        ],
        buy_search="mt7925u USB WiFi 7 Linux",
        notes="WiFi 7. Requires kernel 6.7+. Limited adapter availability as of 2025.",
    ),
    UsbChipset(
        chipset="mt7612u",
        driver="mt76x2u",
        ap_sta=True,
        min_kernel="4.19",
        wifi_gen="WiFi 5",
        vid_pids=[
            ("0e8d", "7612"),
            ("7392", "b711"),
            ("2357", "0103"),
            ("0b05", "17d1"),
            ("0846", "9053"),
        ],
        buy_search="mt7612u USB WiFi Linux",
        notes="Mature, rock-solid driver. AC1200 dual-band. Plug and play on almost any Linux distro.",
    ),
    UsbChipset(
        chipset="mt7610u",
        driver="mt76x0u",
        ap_sta=True,
        min_kernel="4.19",
        wifi_gen="WiFi 5",
        vid_pids=[
            ("0e8d", "7610"),
            ("7392", "a711"),
            ("2357", "0105"),
        ],
        buy_search="mt7610u USB WiFi Linux",
        notes="AC600 single-band 5GHz. Very stable. Good for hotspot-only dongle use.",
    ),
]


# Adapters that first appear as a USB "driver CD" (mass storage) and only become
# Wi-Fi adapters once switched, which usb_modeswitch normally does when plugged in.
DRIVER_CD_IDS = frozenset(
    {
        ("0bda", "1a2b"),  # Realtek RTL8188GU / RTL8821CU / RTL8811CU and others
        ("0e8d", "2870"),  # MediaTek
    }
)


@dataclass
class UsbWifiDevice:
    vid: str
    pid: str
    name: str
    interface: Optional[str]
    driver: Optional[str]
    chipset_db: Optional[UsbChipset]
    driver_cd: bool = False  # still in its driver-CD mode, see DRIVER_CD_IDS


def scan_usb_wifi() -> List[UsbWifiDevice]:
    usb_root = Path("/sys/bus/usb/devices")
    if not usb_root.exists():
        return []
    names = _lsusb_names()
    found = (_device(dev_path, names) for dev_path in sorted(usb_root.iterdir()))
    return [device for device in found if device is not None]


def _lsusb_names() -> Dict[Tuple[str, str], str]:
    """(bus, device) -> the name lsusb gives it."""
    names: Dict[Tuple[str, str], str] = {}
    for line in shell.out(["lsusb"]).splitlines():
        m = re.match(r"Bus (\d+) Device (\d+): ID [0-9a-f]{4}:[0-9a-f]{4}\s+(.*)", line, re.IGNORECASE)
        if m:
            names[(m.group(1).zfill(3), m.group(2).zfill(3))] = m.group(3).strip()
    return names


def _chipset(vid: str, pid: str) -> Optional[UsbChipset]:
    return next((cs for cs in USB_CHIPSET_DB if (vid, pid) in cs.vid_pids), None)


def _device(dev_path: Path, names: Dict[Tuple[str, str], str]) -> Optional[UsbWifiDevice]:
    """The Wi-Fi adapter at ``dev_path`` in sysfs; None if it is something else (or gone)."""
    try:
        vid = (dev_path / "idVendor").read_text().strip().lower()
        pid = (dev_path / "idProduct").read_text().strip().lower()
    except OSError:
        return None  # not a device (a hub port, an interface), or it vanished
    try:
        bus_device = (
            (dev_path / "busnum").read_text().strip().zfill(3),
            (dev_path / "devnum").read_text().strip().zfill(3),
        )
        name = names.get(bus_device, "")
    except OSError:
        name = ""  # device vanished or sysfs entry unreadable; keep the name empty
    chipset = _chipset(vid, pid)
    iface, driver = _find_usb_iface_by_path(dev_path)
    driver_cd = (vid, pid) in DRIVER_CD_IDS
    if not chipset and not driver_cd and not _looks_like_wifi(dev_path, iface, name):
        return None
    return UsbWifiDevice(
        vid=vid, pid=pid, name=name, interface=iface, driver=driver, chipset_db=chipset, driver_cd=driver_cd
    )


# USB interface classes of devices that are never a Wi-Fi adapter: audio, HID
# (keyboards, mice and their "wireless" receivers), mass storage, Bluetooth.
_NOT_WIFI_CLASSES = frozenset({"01", "03", "08", "e0"})
_WIFI_KEYWORDS = ("wireless", "wlan", "wifi", "802.11", "wi-fi", "mediatek", "ralink")


def _looks_like_wifi(dev_path: Path, iface: Optional[str], name: str) -> bool:
    """Is a USB device that isn't in the chipset list a Wi-Fi adapter?"""
    if iface is not None and (paths.SYSFS_NET / iface / "phy80211").exists():
        return True  # the kernel already says so
    if not any(k in name.lower() for k in _WIFI_KEYWORDS):
        return False
    classes = set()
    try:
        for sub in dev_path.iterdir():
            try:
                classes.add((sub / "bInterfaceClass").read_text().strip().lower())
            except OSError:
                continue  # not an interface directory
    except OSError:
        return True  # unplugged meanwhile; trust the name
    return not classes or not classes <= _NOT_WIFI_CLASSES


def _find_usb_iface_by_path(dev_path: Path) -> Tuple[Optional[str], Optional[str]]:
    for subdir in dev_path.iterdir():
        if not subdir.is_dir():
            continue
        net_dir = subdir / "net"
        if net_dir.exists():
            try:
                ifaces = [p.name for p in net_dir.iterdir()]
            except OSError:
                continue
            if ifaces:
                iface = ifaces[0]
                driver = None
                driver_link = subdir / "driver"
                if driver_link.is_symlink():
                    try:
                        driver = os.path.basename(os.readlink(str(driver_link)))
                    except OSError:
                        pass  # driver link vanished; report it as unknown
                return iface, driver
    return None, None
