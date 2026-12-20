"""Virtual AP interfaces and addressing."""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Optional, Tuple

from ..core import paths, shell

logger = logging.getLogger(__name__)


def ap_name(base_iface: str) -> str:
    # Interface names max out at 15 chars (IFNAMSIZ - 1); USB adapters are
    # often already 15 (e.g. wlx00c0ca123456).
    return f"{base_iface[:12]}_ap"


def random_mac() -> str:
    """Random locally administered, unicast MAC (first octet 0x02)."""
    return "02:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(5))


def exists(name: str) -> bool:
    return (paths.SYSFS_NET / name).exists()


def delete(name: str) -> shell.Result:
    return shell.run(["iw", "dev", name, "del"])


def create_virtual_ap(base_iface: str) -> Tuple[str, str]:
    """Create ``<base>_ap`` with its own MAC; the base keeps its MAC so NM keeps the STA link."""
    name = ap_name(base_iface)
    if exists(name):
        delete(name)
    shell.run(["iw", "dev", base_iface, "interface", "add", name, "type", "__ap"]).check(
        f"Creating virtual interface {name}"
    )
    mac = random_mac()
    shell.run(["ip", "link", "set", name, "down"])
    if not shell.run(["ip", "link", "set", name, "address", mac]).ok:
        logger.warning("Could not set a separate MAC on %s; some drivers reject duplicate MACs.", name)
    return name, mac


def is_broadcasting(name: str) -> bool:
    """True when ``name`` is an AP (or Wi-Fi Direct group owner) that is actually up.

    A virtual interface created with ``type __ap`` reports "type AP" right away,
    before anything runs on it, so the type alone proves nothing: only a
    running one has an SSID.
    """
    info = shell.out(["iw", "dev", name, "info"])
    return ("type AP" in info or "type P2P-GO" in info) and "\tssid " in info.replace("    ", "\t")


def current_channel(name: str) -> Tuple[Optional[int], Optional[int]]:
    """The channel number ``name`` is on and its width (MHz); None for what the driver doesn't say."""
    info = shell.out(["iw", "dev", name, "info"])
    number = re.search(r"^\s*channel (\d+)", info, re.MULTILINE)
    width = re.search(r"width: (\d+) MHz", info)
    return int(number.group(1)) if number else None, int(width.group(1)) if width else None


def wait_for_broadcast(name: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if is_broadcasting(name):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def assign_address(name: str, cidr: str) -> None:
    # IPv4 only: the link-local IPv6 address, which router advertisements are sent from, is
    # made by the kernel only when the link comes up (hostapd has brought it up already).
    shell.run(["ip", "-4", "addr", "flush", "dev", name])
    shell.run(["ip", "-6", "addr", "flush", "dev", name, "scope", "global"])  # all but link-local
    shell.run(["ip", "addr", "add", cidr, "dev", name]).check(f"Assigning {cidr} to {name}")
    shell.run(["ip", "link", "set", name, "up"])
