"""The guest network: a second network on the same card, next to the hotspot's (hostapd only).

It has an interface, a hostapd, a dnsmasq and addresses of its own, and a wall around it
(:mod:`..guestwall`), so it comes and goes while the hotspot's own network stays as it is.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from ...core import fsutil, paths, selinux
from ...core.errors import SetupError
from ...schema import GuestJson
from ...state import HotspotState
from .. import clients, dnsmasq, guestwall, hostapd, iface, networkd, nm, subnet, supervisor, vpnwall
from ..channels import Channel

READY_SECONDS = 8.0  # for hostapd to be on the air


@dataclass(frozen=True)
class GuestNetwork:
    """What the guest network is to be like."""

    ssid: str
    password: str
    wpa3: bool = False
    metered: bool = False
    blocked: List[str] = field(default_factory=list)  # dnsmasq's options for the sites no device reaches


def hostapd_daemon() -> supervisor.Daemon:
    conf = str(paths.GUEST_HOSTAPD_CONF)
    return supervisor.Daemon(
        name="hostapd",
        instance="-guest",
        foreground=["hostapd", conf],
        background=["hostapd", "-B", "-P", str(paths.GUEST_HOSTAPD_PID), conf],
        pidfile=paths.GUEST_HOSTAPD_PID,
    )


def dnsmasq_daemon() -> supervisor.Daemon:
    conf = f"--conf-file={paths.GUEST_DNSMASQ_CONF}"
    return supervisor.Daemon(
        name="dnsmasq",
        instance="-guest",
        foreground=["dnsmasq", "--keep-in-foreground", conf],
        background=["dnsmasq", conf, f"--pid-file={paths.GUEST_DNSMASQ_PID}"],
        pidfile=paths.GUEST_DNSMASQ_PID,
    )


def on_air(state: HotspotState) -> bool:
    """Can guests join now?"""
    return state.guest is not None and iface.is_broadcasting(state.guest["interface"])


def sync(state: HotspotState, wanted: Optional[GuestNetwork]) -> bool:
    """Bring the guest network of the running hotspot in line with ``wanted`` (None: there is none);
    True if that changed anything. SetupError if it can't be had: then there is none."""
    if wanted is None:
        if state.guest is None and guestwall.remembered() is None:  # or a start was killed before it said so
            return False
        clean_up()
        state.guest = None
        return True
    sup = supervisor.get(state.supervisor)
    try:
        running = state.guest if on_air(state) and sup.running(hostapd_daemon()) else None
        if running and _read(paths.GUEST_HOSTAPD_CONF) == _hostapd_conf(state, running["interface"], wanted):
            return _serve(state, running, wanted)
        _start(state, wanted)
    except (SetupError, OSError) as exc:
        clean_up()
        state.guest = None
        raise exc if isinstance(exc, SetupError) else SetupError(str(exc)) from exc
    return True


def _start(state: HotspotState, wanted: GuestNetwork) -> None:
    clean_up()
    sup, name = supervisor.get(state.supervisor), iface.guest_name(state.ap_interface)
    net = subnet.pick(subnet.networks_in_use())
    gateway = subnet.addresses(net)[0]
    nm.keep_away(state.ap_interface, name)
    networkd.keep_away(state.ap_interface, name)
    # The wall stands before there is anything to keep in.
    guestwall.apply(name, str(net), gateway, plain_dns=bool(wanted.blocked))
    iface.create_ap(state.base_interface, name)
    nm.set_managed(name, False)
    iface.disable_ipv6(name)  # guests get none (and the wall drops what they send by it)
    fsutil.atomic_write(paths.GUEST_HOSTAPD_CONF, _hostapd_conf(state, name, wanted), mode=0o600, label=selinux.HOSTAPD)
    hostapd_d = hostapd_daemon()
    sup.start(hostapd_d)
    if not hostapd.wait_enabled(name, READY_SECONDS, alive=lambda: sup.running(hostapd_d)):
        logs = sup.logs(hostapd_d)
        raise SetupError(
            f"The card or its driver didn't start a second network.{selinux.explain(logs)}",
            hints=logs.splitlines()[-3:],
        )
    iface.assign_address(name, f"{gateway}/{net.prefixlen}")
    guest: GuestJson = {"interface": name, "ssid": wanted.ssid, "subnet": str(net), "gateway": gateway}
    _serve(state, guest, wanted)
    state.guest = guest
    clients.add_interface(state, name)


def _hostapd_conf(state: HotspotState, name: str, wanted: GuestNetwork) -> str:
    """hostapd's configuration, on the hotspot's channel. Plain 20 MHz: any card that has two networks
    does that, and most of the air stays with your own devices."""
    country = re.search(r"^country_code=(\w+)$", _read(paths.HOSTAPD_CONF) or "", re.MULTILINE)
    network = hostapd.Network(
        wanted.ssid, wanted.password, deny_file=str(paths.HOSTAPD_DENY), wpa3=wanted.wpa3
    )  # a device you blocked can't come back as a guest
    return hostapd.render(
        hostapd.HostapdConfig(
            name,
            Channel(state.channel, state.band),
            country.group(1) if country else None,
            str(paths.HOSTAPD_CTRL_DIR),
            network,
            isolate=True,
        )
    )


def _serve(state: HotspotState, guest: GuestJson, wanted: GuestNetwork) -> bool:
    """Addresses and DNS for guests; True if that changed anything."""
    _, first, last = subnet.addresses(ipaddress.IPv4Network(guest["subnet"]))
    conf = dnsmasq.render(
        dnsmasq.DnsmasqConfig(
            guest["interface"],
            guest["gateway"],
            first,
            last,
            str(paths.GUEST_LEASES),
            metered=wanted.metered,
            blocked=wanted.blocked,
            guests=True,
            upstream=(by_vpn := vpnwall.guests_ask()),
        )
    )
    guestwall.apply(guest["interface"], guest["subnet"], guest["gateway"], plain_dns=bool(wanted.blocked))
    sup, daemon = supervisor.get(state.supervisor), dnsmasq_daemon()
    changed = _read(paths.GUEST_DNSMASQ_CONF) != conf or not sup.running(daemon)
    if changed:
        fsutil.atomic_write(paths.GUEST_DNSMASQ_CONF, conf, label=selinux.DNSMASQ)
        dnsmasq.start(sup, daemon, guest["gateway"])  # in place of the one that runs
    if by_vpn is not None:
        vpnwall.let_guests_ask()  # not before: the one that ran asked past the VPN
    return changed


def clean_up() -> None:
    """Take the guest network down, if there is one, also one that a killed start left; never fails.
    The wall goes last."""
    wall = guestwall.remembered()
    if wall is None:
        return
    for daemon in (hostapd_daemon(), dnsmasq_daemon()):
        supervisor.stop_left_behind(daemon)
    if iface.exists(wall["iface"]):
        iface.delete(wall["iface"])
    for path in (paths.GUEST_HOSTAPD_CONF, paths.GUEST_DNSMASQ_CONF, paths.GUEST_LEASES):
        fsutil.remove(path)
    guestwall.clean_up()


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None
