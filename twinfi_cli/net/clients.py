"""Hotspot clients: who is connected, kicking/blocking, and per-client rate limits."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional

from ..core import paths, shell
from ..core.errors import SetupError, UsageError
from ..schema import ClientJson, LimitRecord
from ..state import HotspotState
from . import dnsmasq, hostapd, iface

_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
PREF_BASE = 49152  # tc filter priorities owned by twinfi start here
# Those of paused devices come before the speed limits', whose filters end the lookup.
PAUSE_BASE = 45056
BLOCK_BASE = 40960  # those of blocked devices come first: they get nothing, not even an address
_PAUSE_PREFS = 3  # for one device: DHCP, IPv4, IPv6
# ``police`` with one outcome either way, not plain "pass" and "drop": those need act_gact, which
# not every kernel has, and this works wherever the speed limits do.
_ONE_OUTCOME = ["action", "police", "rate", "8kbit", "burst", "1k", "conform-exceed"]
CAPPED_KBPS = 256  # a device past the data_cap: enough for messages, not for video


@dataclass(frozen=True)
class StationStats:
    """What the radio knows about a connected device, from the device's side: what it
    downloaded is what the hotspot sent. None where the driver doesn't say."""

    download_bytes: Optional[int] = None
    upload_bytes: Optional[int] = None
    signal_dbm: Optional[int] = None
    connected_seconds: Optional[int] = None

    def both_ways(self) -> Optional[int]:
        """Bytes this connection carried, download and upload; None if the driver doesn't say."""
        if self.download_bytes is None or self.upload_bytes is None:
            return None
        return self.download_bytes + self.upload_bytes


# `iw station dump` field -> StationStats field. "tx" is the hotspot sending, so the
# device's download.
_STATION_FIELDS = {
    "tx bytes": "download_bytes",
    "rx bytes": "upload_bytes",
    "signal": "signal_dbm",
    "connected time": "connected_seconds",
}
_STATION_RE = re.compile(r"^Station\s+([0-9a-fA-F:]{17})", re.MULTILINE)
_NUMBER_RE = re.compile(r"-?\d+")


@dataclass
class Client:
    mac: str
    ip: str = ""
    hostname: str = ""
    name: str = ""  # the name you gave it
    guest: bool = False  # on the guest network
    person: Optional[str] = None  # whose own password it joined with (services.overview)
    limit_kbps: Optional[int] = None
    blocked: bool = False
    # The radio's numbers (see StationStats), one field per key of ClientJson.
    download_bytes: Optional[int] = None
    upload_bytes: Optional[int] = None
    signal_dbm: Optional[int] = None
    connected_seconds: Optional[int] = None
    used_bytes: Optional[int] = None  # since the hotspot started (see ClientJson)
    capped: bool = False  # slowed for passing the data_cap
    cap_bytes: Optional[int] = None  # its data cap, and what counts against it (services.overview.count_caps)
    cap_used_bytes: Optional[int] = None
    paused: bool = False  # has no internet now
    screen_time_seconds: Optional[int] = None  # used today, with a screen time (services.overview.count_screen_time)

    def to_dict(self) -> ClientJson:
        return {
            "mac": self.mac,
            "ip": self.ip,
            "hostname": self.hostname,
            "name": self.name,
            "guest": self.guest,
            "person": self.person,
            "limit_kbps": self.limit_kbps,
            "blocked": self.blocked,
            "download_bytes": self.download_bytes,
            "upload_bytes": self.upload_bytes,
            "signal_dbm": self.signal_dbm,
            "connected_seconds": self.connected_seconds,
            "used_bytes": self.used_bytes,
            "capped": self.capped,
            "cap_bytes": self.cap_bytes,
            "cap_used_bytes": self.cap_used_bytes,
            "paused": self.paused,
            "screen_time_seconds": self.screen_time_seconds,
        }


def parse_station_dump(text: str) -> Dict[str, StationStats]:
    """mac -> its statistics, in the order ``iw dev <ap> station dump`` lists the devices."""
    stations: Dict[str, StationStats] = {}
    blocks = _STATION_RE.split(text)[1:]  # [mac, body, mac, body, ...]
    for mac, body in zip(blocks[::2], blocks[1::2], strict=True):
        values: Dict[str, int] = {}
        for line in body.splitlines():
            key, sep, value = line.strip().partition(":")
            field = _STATION_FIELDS.get(key.strip())
            number = _NUMBER_RE.search(value) if sep and field else None
            if field and number:
                values[field] = int(number.group())
        stations[mac.lower()] = StationStats(**values)
    return stations


def parse_neigh(text: str) -> Dict[str, str]:
    """mac -> ip from ``ip -4 neigh show dev <iface>``."""
    table = {}
    for line in text.splitlines():
        match = re.match(r"^(\S+)\s.*lladdr\s+([0-9a-fA-F:]{17})", line)
        if match:
            table[match.group(2).lower()] = match.group(1)
    return table


def stations(state: HotspotState) -> Dict[str, StationStats]:
    """The connected devices and their statistics.

    With hostapd, hostapd says who is connected (the radio also lists devices
    still authenticating); the radio gives the statistics either way. A blocked
    device can join the others all the same, but doesn't count: see :func:`keep_out`.
    """
    radio = _on_radio(state)
    if state.method == "hostapd":
        macs = hostapd.stations(state.ap_interface)
        if macs is not None:
            macs += [mac for mac in guests(state) if mac not in macs]
            return {mac: radio.get(mac, StationStats()) for mac in macs}
    return {mac: stats for mac, stats in radio.items() if mac not in state.block_filters}


def sent_to(state: HotspotState, mac: str) -> Optional[int]:
    """The bytes the radio sent to a device since it joined; None if it isn't there or that isn't counted."""
    return _on_radio(state).get(mac, StationStats()).download_bytes


def guests(state: HotspotState) -> List[str]:
    """The devices on the guest network; without root, the radio says."""
    if state.guest is None:
        return []
    name = state.guest["interface"]
    macs = hostapd.stations(name)
    return list(parse_station_dump(shell.out(["iw", "dev", name, "station", "dump"]))) if macs is None else macs


def _interfaces(state: HotspotState) -> List[str]:
    """The hotspot's interface, and the guest network's while it is there: a device's limits and blocks
    hold on both."""
    guest = state.guest["interface"] if state.guest is not None else None
    return [state.ap_interface, *([guest] if guest is not None and iface.exists(guest) else [])]


def _on_radio(state: HotspotState) -> Dict[str, StationStats]:
    found: Dict[str, StationStats] = {}
    for name in reversed(_interfaces(state)):
        found.update(parse_station_dump(shell.out(["iw", "dev", name, "station", "dump"])))
    return found


def _leases(path: Path) -> Dict[str, Dict[str, str]]:
    try:
        return {lease["mac"]: lease for lease in dnsmasq.parse_leases(path.read_text(encoding="utf-8"))}
    except OSError:
        return {}


def _neighbours(name: str) -> Dict[str, str]:
    return parse_neigh(shell.out(["ip", "-4", "neigh", "show", "dev", name]))


def anyone_connected(state: HotspotState) -> bool:
    """Is any device connected to the hotspot? Cheaper than :func:`list_clients`: no names or leases."""
    return bool(stations(state))


def _used(stats: StationStats, counted: Optional[int]) -> Optional[int]:
    """Bytes since the start: what the watcher counted, but never less than this connection's."""
    this = stats.both_ways()
    return this if counted is None else max(counted, this or 0)


def list_clients(
    state: HotspotState, names: Optional[Mapping[str, str]] = None, used: Optional[Mapping[str, int]] = None
) -> List[Client]:
    """Currently associated stations, enriched with DHCP lease / neighbour info, ``names``
    (MAC -> the name you gave the device) and ``used`` (MAC -> bytes since the start, as the
    watcher counted them; without it, the current connection's).

    Leases alone aren't used for this: they outlive disconnects by hours and
    miss clients with static IPs.
    """
    on_guest_network = guests(state)
    # Each network's own: a device that changed networks has a lease on the other one still.
    own = _leases(paths.DNSMASQ_LEASES), _neighbours(state.ap_interface)
    guest = (_leases(paths.GUEST_LEASES), _neighbours(state.guest["interface"])) if state.guest is not None else own
    clients = []
    for mac, stats in stations(state).items():
        leases, neigh = guest if mac in on_guest_network else own
        lease = leases.get(mac, {})
        clients.append(
            Client(
                mac=mac,
                ip=lease.get("ip") or neigh.get(mac, ""),
                hostname=lease.get("hostname", ""),
                name=(names or {}).get(mac, ""),
                limit_kbps=saved_kbps(state.client_limits, mac),
                blocked=mac in state.blocked,
                download_bytes=stats.download_bytes,
                upload_bytes=stats.upload_bytes,
                signal_dbm=stats.signal_dbm,
                connected_seconds=stats.connected_seconds,
                used_bytes=_used(stats, (used or {}).get(mac)),
                capped=mac in state.capped,
                paused=mac in state.paused,
                guest=mac in on_guest_network,
            )
        )
    return clients


def _given_name(client: Client) -> str:
    return client.name


def _hostname(client: Client) -> str:
    return client.hostname


def _named(clients: List[Client], needle: str, name_of: Callable[[Client], str]) -> Optional[Client]:
    """The one client ``name_of`` calls ``needle`` (any case); UsageError if several are."""
    named = [c for c in clients if name_of(c).lower() == needle]
    if len(named) > 1:
        raise UsageError(f"Several clients are named '{needle}'; use the MAC address instead.")
    return named[0] if named else None


def resolve(clients: List[Client], identifier: str) -> Client:
    """Find a client by exact MAC, then exact IP, then a *unique* name you gave it, then hostname.

    Hostnames are client-chosen, so they're matched last and only when they
    identify exactly one client.
    """
    needle = identifier.strip().lower()
    if not needle:
        raise UsageError("Client identifier cannot be empty.")
    for client in clients:
        if client.mac.lower() == needle:
            return client
    for client in clients:  # an IP only after every MAC
        if client.ip.lower() == needle:
            return client
    # The names you gave devices before the names they give themselves.
    named = _named(clients, needle, _given_name) or _named(clients, needle, _hostname)
    if named is not None:
        return named
    if _MAC_RE.match(needle):
        return Client(mac=needle)  # e.g. unblocking a client that is no longer connected
    raise UsageError(f"No connected client matches '{identifier}'.", hints=["List clients with: twinfi clients"])


def disconnect(state: HotspotState, mac: str, block: bool) -> None:
    """Send ``mac`` away; it may join again unless it is to ``block``."""
    if block:
        block_device(state, mac)
    if state.method == "hostapd":
        sent = [hostapd.deauthenticate(name, mac) for name in _interfaces(state)]
        if block or any(sent):
            return
    gone = shell.run(["iw", "dev", state.ap_interface, "station", "del", mac])
    if not block:  # a blocked one may have left already, or keep_out tries again
        gone.check(f"Disconnecting {mac}")


def block_device(state: HotspotState, mac: str) -> None:
    """Keep ``mac`` out, though it knows the password; SetupError if it can't be done.

    hostapd refuses it. The other methods have no such list: there, nothing the device sends or
    gets passes this computer. It can still join, which :func:`keep_out` is for.
    """
    if state.method == "hostapd":
        for name in _interfaces(state):
            # A guest network that went down reads the list when it is back.
            if not hostapd.deny(name, mac) and (name == state.ap_interface or iface.is_broadcasting(name)):
                raise SetupError(f"hostapd refused to block {mac}.")
    elif mac not in state.block_filters:
        pref = BLOCK_BASE
        while pref in state.block_filters.values():
            pref += 1
        _add_filters(state.ap_interface, _block_filters(state.ap_interface, pref, mac), f"Could not block {mac}", 1)
        state.block_filters[mac] = pref
    if mac not in state.blocked:
        state.blocked.append(mac)
    if state.method == "hostapd":
        hostapd.write_acl_files(state.allowed_macs, state.blocked)


def keep_out(state: HotspotState) -> List[str]:
    """Send away the blocked devices that joined again, where hostapd doesn't refuse them: the radio
    may pass what they send to the other devices without this computer seeing it. Returns them."""
    back = [mac for mac in _on_radio(state) if mac in state.block_filters] if state.block_filters else []
    for mac in back:
        shell.run(["iw", "dev", state.ap_interface, "station", "del", mac])
    return back


def unblock(state: HotspotState, mac: str) -> None:
    if state.method == "hostapd":
        hostapd.allow(state.ap_interface, mac, allowlisted=mac in state.allowed_macs)
        for name in _interfaces(state)[1:]:  # guests need no place on the allowlist
            hostapd.allow(name, mac)
    pref = state.block_filters.pop(mac, None)
    if pref is not None:
        _delete_filters(state.ap_interface, pref)
    if mac in state.blocked:
        state.blocked.remove(mac)
    if state.method == "hostapd":
        hostapd.write_acl_files(state.allowed_macs, state.blocked)


def saved_kbps(limits: Dict[str, LimitRecord], mac: str) -> Optional[int]:
    record = limits.get(mac)
    return record["kbps"] if record is not None else None


def allocate_pref(limits: Dict[str, LimitRecord], mac: str) -> int:
    """A tc filter priority unique to this MAC for the hotspot's lifetime.

    (apsta <= 0.6 derived it from a hash of the MAC, so two clients could
    collide and silently overwrite each other's limits.)
    """
    if mac in limits:
        return limits[mac]["pref"]
    used = {entry["pref"] for entry in limits.values()}
    pref = PREF_BASE
    while pref in used:
        pref += 1
    return pref


def _tc_filters(ap_iface: str, pref: int, mac: str, kbps: int) -> List[List[str]]:
    police = ["action", "police", "rate", f"{kbps}kbit", "burst", "64k", "conform-exceed", "drop"]
    # ingress on the AP = client upload; egress = client download.
    return [
        [
            "tc",
            "filter",
            "add",
            "dev",
            ap_iface,
            "ingress",
            "pref",
            str(pref),
            "protocol",
            "all",
            "flower",
            "src_mac",
            mac,
            *police,
        ],
        [
            "tc",
            "filter",
            "add",
            "dev",
            ap_iface,
            "egress",
            "pref",
            str(pref),
            "protocol",
            "all",
            "flower",
            "dst_mac",
            mac,
            *police,
        ],
    ]


def _block_filters(ap_iface: str, pref: int, mac: str) -> List[List[str]]:
    add = ["tc", "filter", "add", "dev", ap_iface]
    return [
        [*add, direction, "pref", str(pref), "protocol", "all", "flower", device, mac, *_ONE_OUTCOME, "drop/drop"]
        for direction, device in (("ingress", "src_mac"), ("egress", "dst_mac"))
    ]


def _add_filters(name: str, filters: List[List[str]], failed: str, prefs: int) -> None:
    """Add ``filters``, which use ``prefs`` priorities, to the interface ``name`` in place of those
    there, all or none; SetupError starting with ``failed``."""
    first = int(filters[0][filters[0].index("pref") + 1])
    _attach_clsact(name)
    for pref in range(first, first + prefs):
        _delete_filters(name, pref)
    for argv in filters:
        result = shell.run(argv)
        if not result.ok:
            for pref in range(first, first + prefs):
                _delete_filters(name, pref)
            raise SetupError(
                f"{failed}: {result.message()}",
                hints=["Needs tc flower and police support in the kernel (cls_flower, act_police)."],
            )


def _delete_filters(ap_iface: str, pref: int) -> None:
    for direction in ("ingress", "egress"):
        shell.run(["tc", "filter", "del", "dev", ap_iface, direction, "pref", str(pref)])


def clear_filters(state: HotspotState) -> None:
    """Remove every speed limit, pause and block from the hotspot's interface, on stop.

    A virtual interface takes its filters with it, but a hotspot on the WiFi
    interface itself (nmcli-single) would leave them on it after the stop.
    """
    for mac in list(state.client_limits):
        clear_limit(state, mac)
    for mac in list(state.paused):
        resume(state, mac)
    for pref in state.block_filters.values():
        _delete_filters(state.ap_interface, pref)
    state.block_filters.clear()
    if state.ap_interface == state.base_interface:
        leftover = "".join(
            shell.out(["tc", "filter", "show", "dev", state.ap_interface, direction])
            for direction in ("ingress", "egress")
        )
        if not leftover.strip():  # nothing else uses the clsact qdisc twinfi added
            shell.run(["tc", "qdisc", "del", "dev", state.ap_interface, "clsact"])


def _on_each(state: HotspotState, prefs: Iterable[int], add: Callable[[str], None]) -> None:
    """``add`` filters, which use ``prefs``, on every interface of the hotspot, or on none."""
    try:
        for name in _interfaces(state):
            add(name)
    except SetupError:
        _delete_each(state, prefs)
        raise


def _delete_each(state: HotspotState, prefs: Iterable[int]) -> None:
    for name in _interfaces(state):
        for pref in prefs:
            _delete_filters(name, pref)


def _attach_clsact(name: str) -> None:
    qdisc = shell.run(["tc", "qdisc", "add", "dev", name, "clsact"])
    # There already, from another device: asked for, since kernels word that error differently.
    if not qdisc.ok and "clsact" not in shell.out(["tc", "qdisc", "show", "dev", name]):
        raise SetupError(f"Could not attach a clsact qdisc: {qdisc.message()}")


def _own_address(state: HotspotState, name: str) -> Optional[str]:
    """This computer's address in the hotspot, or on the guest network; NetworkManager chooses it in its modes."""
    if state.guest is not None and name == state.guest["interface"]:
        return state.guest["gateway"]
    if state.gateway:
        return state.gateway
    found = re.search(r"\binet ([\d.]+)", shell.out(["ip", "-4", "-o", "addr", "show", "dev", state.ap_interface]))
    return found.group(1) if found else None


def _pause_filters(ap_iface: str, pref: int, mac: str, gateway: Optional[str]) -> List[List[str]]:
    """No IP traffic to or from ``mac`` except DHCP with this computer, so it stays connected and
    keeps its address (port 67 elsewhere would be a way out). What isn't IP (the WPA handshake,
    ARP) passes too.
    """
    police = _ONE_OUTCOME
    dhcp = [("ingress", ["src_mac", mac, "ip_proto", "udp", "dst_ip", "255.255.255.255", "dst_port", "67"])]
    if gateway:
        dhcp += [
            ("ingress", ["src_mac", mac, "ip_proto", "udp", "dst_ip", gateway, "dst_port", "67"]),
            ("egress", ["dst_mac", mac, "ip_proto", "udp", "src_ip", gateway, "src_port", "67"]),
        ]
    add = ["tc", "filter", "add", "dev", ap_iface]
    passed = [
        [*add, direction, "pref", str(pref), "protocol", "ip", "flower", *match, *police, "pass/pass"]
        for direction, match in dhcp
    ]
    dropped: List[List[str]] = []
    for direction, device in (("ingress", "src_mac"), ("egress", "dst_mac")):
        base, match = [*add, direction], ["flower", device, mac]
        dropped += [
            [*base, "pref", str(pref + 1), "protocol", "ip", *match, *police, "drop/drop"],
            [*base, "pref", str(pref + 2), "protocol", "ipv6", *match, *police, "drop/drop"],
        ]
    return passed + dropped


def pause(state: HotspotState, mac: str) -> None:
    """Take the internet from ``mac``, which stays connected; SetupError if it can't be done."""
    if mac in state.paused:
        return
    pref = PAUSE_BASE
    while pref in state.paused.values():
        pref += _PAUSE_PREFS
    _on_each(state, range(pref, pref + _PAUSE_PREFS), lambda name: _pause_on(state, name, mac, pref))
    state.paused[mac] = pref


def _pause_on(state: HotspotState, name: str, mac: str, pref: int) -> None:
    filters = _pause_filters(name, pref, mac, _own_address(state, name))
    _add_filters(name, filters, f"Could not pause {mac}", _PAUSE_PREFS)


def resume(state: HotspotState, mac: str) -> None:
    """Give ``mac`` its internet back."""
    pref = state.paused.pop(mac, None)
    if pref is not None:
        _delete_each(state, range(pref, pref + _PAUSE_PREFS))


def set_limit(state: HotspotState, mac: str, kbps: int) -> None:
    if kbps <= 0:
        raise UsageError("The limit must be a positive number of Kbps.")
    pref = allocate_pref(state.client_limits, mac)
    _on_each(state, [pref], lambda name: _limit_on(name, mac, pref, kbps))
    state.client_limits[mac] = {"pref": pref, "kbps": kbps}


def _limit_on(name: str, mac: str, pref: int, kbps: int) -> None:
    _add_filters(name, _tc_filters(name, pref, mac, kbps), "Could not apply the limit", 1)


def add_interface(state: HotspotState, name: str) -> None:
    """Have the limits and pauses made so far hold on the interface ``name`` too, which is new."""
    for mac, record in state.client_limits.items():
        _limit_on(name, mac, record["pref"], record["kbps"])
    for mac, pref in state.paused.items():
        _pause_on(state, name, mac, pref)


def effective_kbps(state: HotspotState, mac: str, kbps: Optional[int]) -> Optional[int]:
    """The speed ``mac`` runs at with ``kbps`` its own limit (None: none): never above
    CAPPED_KBPS while it is over the data_cap."""
    if mac in state.capped:
        return min(kbps, CAPPED_KBPS) if kbps else CAPPED_KBPS
    return kbps


def apply_kbps(state: HotspotState, mac: str, kbps: Optional[int]) -> Optional[int]:
    """Run ``mac`` at its limit ``kbps`` (None: none) within its data cap; returns the speed it runs at."""
    speed = effective_kbps(state, mac, kbps)
    if speed is None:
        clear_limit(state, mac)
    elif saved_kbps(state.client_limits, mac) != speed:
        set_limit(state, mac, speed)
    return speed


def clear_limit(state: HotspotState, mac: str) -> bool:
    entry = state.client_limits.pop(mac, None)
    if entry is None:
        return False
    _delete_each(state, [entry["pref"]])
    return True
