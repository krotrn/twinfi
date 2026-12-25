"""The VPN connections this computer has: which are up, and which one the hotspot's devices go through.

Who connects a VPN makes no difference here: NetworkManager (for those made from a file, .nmvpn), wg-quick,
OpenVPN or the VPN's own program. A VPN is an interface, such as wg0 or tun0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..core import shell

AUTO = "auto"  # the setting that stands for the VPN that is up
# The kernel's kinds of tunnel. One of another kind may still be point-to-point, as PPP is.
KINDS = ("wireguard", "tun", "ovpn", "ovpn-dco", "amneziawg", "ppp", "vti", "xfrm", "gre", "ipip", "sit")
# "auto" takes only these: a ppp0 may well be the internet connection itself.
SURE_KINDS = ("wireguard", "tun", "ovpn", "ovpn-dco", "amneziawg")
OUR_TABLE = "7477"  # the routing table twinfi makes for the devices (.vpnwall)
PROBE = "1.1.1.1"  # any address on the internet: only looked up, nothing is sent
# Asked, through the VPN, when it names no DNS server of its own: Quad9 and Cloudflare.
PUBLIC_DNS = ("9.9.9.9", "1.1.1.1")

_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


@dataclass(frozen=True)
class Tunnel:
    """A VPN's interface."""

    name: str
    kind: str
    mtu: int
    up: bool
    point_to_point: bool  # else it is a network, with a gateway to send to


def tunnels() -> List[Tunnel]:
    """Every VPN on this computer, up or not."""
    found = _tunnels()
    if all(tunnel.kind in SURE_KINDS for tunnel in found):
        return found
    uplinks = set(re.findall(r"\bdev (\S+)", shell.out(["ip", "-4", "route", "show", "default"])))
    uplinks |= {_own_route() or ""}
    return [t for t in found if t.kind in SURE_KINDS or t.name not in uplinks or _is_networkmanagers_vpn(t)]


def _is_networkmanagers_vpn(tunnel: Tunnel) -> bool:
    """Does NetworkManager say that ``tunnel`` is a VPN of its own? Mobile and PPPoE connections are PPP as
    well as L2TP and PPTP, and nothing else tells them apart: what isn't known for sure is no VPN."""
    if tunnel.kind != "ppp" or not shell.have("nmcli"):
        return False
    own = set(addresses(tunnel.name))
    active = shell.out(["nmcli", "-t", "-f", "UUID,TYPE", "connection", "show", "--active"])
    for uuid in re.findall(r"^([^:\s]+):vpn$", active, re.MULTILINE):
        # The interface it names is the one below the VPN; the address is the VPN's.
        if own & set(_IPV4.findall(shell.out(["nmcli", "-g", "IP4.ADDRESS", "connection", "show", uuid]))):
            return True
    return False


def refusal(name: str) -> Optional[str]:
    """Why ``name``, which looks like a tunnel, is no VPN: devices sent there would go out unprotected."""
    looks = any(tunnel.name == name for tunnel in _tunnels())
    if not looks or any(tunnel.name == name for tunnel in tunnels()):
        return None
    return f"{name} is this computer's own internet connection, not a VPN."


def _tunnels() -> List[Tunnel]:
    """Everything that looks like one."""
    try:
        links: object = json.loads(shell.out(["ip", "-d", "-j", "link", "show"]) or "[]")
    except ValueError:
        return []
    found = [_tunnel(link) for link in links if isinstance(link, dict)] if isinstance(links, list) else []
    return [tunnel for tunnel in found if tunnel is not None]


def _tunnel(link: Dict[object, object]) -> Optional[Tunnel]:
    name, mtu, given = link.get("ifname"), link.get("mtu"), link.get("flags")
    flags: List[object] = given if isinstance(given, list) else []
    info = link.get("linkinfo")
    kind = info.get("info_kind") if isinstance(info, dict) else None
    kind = kind if isinstance(kind, str) else ""
    if not isinstance(name, str) or not isinstance(mtu, int) or "master" in link:
        return None  # a bridge's port is a virtual machine's
    if kind not in KINDS and "POINTOPOINT" not in flags:
        return None
    return Tunnel(name, kind, mtu, "UP" in flags, "POINTOPOINT" in flags or "NOARP" in flags)


def find(setting: str, current: Optional[str] = None) -> Tuple[Optional[Tunnel], Optional[str]]:
    """The VPN the setting stands for, if it is up; else None and why, in words.

    "auto" is the one this computer's own internet goes through, else the only one up, else the one
    used until now (``current``).
    """
    known = tunnels()
    if setting != AUTO:
        named = next((tunnel for tunnel in known if tunnel.name == setting), None)
        if named is not None and named.up:
            return named, None
        return None, refusal(setting) or f"The VPN {setting} isn't up."
    up = [tunnel for tunnel in known if tunnel.up and tunnel.kind in SURE_KINDS]
    if not up:
        return None, "No VPN is up on this computer."
    own = _own_route()
    # Tailscale's connects your own devices, and a tap may be a virtual machine's: the internet is
    # behind them only if this computer's is.
    others = [t for t in up if t.name == own or (t.point_to_point and not t.name.startswith("tailscale"))]
    for tunnel in others:
        if tunnel.name == own or len(others) == 1:
            return tunnel, None
    if not others:
        return None, "No VPN to the internet is up on this computer."
    for tunnel in others:
        if tunnel.name == current:
            return tunnel, None
    names = ", ".join(tunnel.name for tunnel in others)
    return None, f"Several VPNs are up ({names}): say which one, such as twinfi vpn on {others[0].name}."


def _own_route() -> Optional[str]:
    """The interface this computer reaches the internet through."""
    match = re.search(r"\bdev (\S+)", shell.out(["ip", "-4", "route", "get", PROBE]))
    return match.group(1) if match else None


def gateway(tunnel: Tunnel) -> Optional[str]:
    """Who to send to on a VPN that is a network (OpenVPN's tap); None if it needs no one, or names no one
    for the internet: the gateway to another network would not do."""
    if tunnel.point_to_point:
        return None
    for line in shell.out(["ip", "-4", "route", "show", "table", "all", "dev", tunnel.name]).splitlines():
        match = re.match(r"(?:default|0\.0\.0\.0/[01]) (?:.* )?via (\S+)", line)
        if match is not None and f" table {OUR_TABLE} " not in f"{line} ":
            return match.group(1)
    return None


def addresses(name: str) -> List[str]:
    """This computer's IPv4 addresses on the VPN ``name``."""
    return re.findall(r"\binet ([\d.]+)", shell.out(["ip", "-4", "-o", "addr", "show", "dev", name]))


def dns_servers(name: str) -> List[str]:
    """The DNS servers of the VPN ``name``, by systemd-resolved or NetworkManager; the public ones if neither
    knows any."""
    for tool, argv in (
        ("resolvectl", ["resolvectl", "dns", name]),
        ("nmcli", ["nmcli", "-g", "IP4.DNS", "device", "show", name]),
    ):
        # "Link 5 (wg0): 10.2.0.1": what follows the name
        found = _IPV4.findall(shell.out(argv).rpartition("): ")[2]) if shell.have(tool) else []
        if found:
            return list(dict.fromkeys(found))[:3]
    return list(PUBLIC_DNS)


def shortfall(tunnel: Tunnel) -> Optional[str]:
    """Why not all of the internet is reached through ``tunnel``, if WireGuard says so (root)."""
    if tunnel.kind != "wireguard" or not shell.have("wg"):
        return None
    allowed = shell.out(["wg", "show", tunnel.name, "allowed-ips"]).split()
    if not allowed or "0.0.0.0/0" in allowed or {"0.0.0.0/1", "128.0.0.0/1"} <= set(allowed):
        return None
    return f"{tunnel.name} takes only some addresses (its AllowedIPs), so devices reach nothing else through it."
