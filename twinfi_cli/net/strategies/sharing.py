"""Sharing the uplink with a hotspot's clients: addresses, DHCP/DNS (dnsmasq) and NAT."""

from __future__ import annotations

import ipaddress
import re
from typing import List, Mapping, Tuple

from ...config import sites
from ...core import fsutil, paths, selinux, shell
from ...core.errors import SetupError
from ...schema import ForwardJson, Ipv6Record
from ...state import HotspotState
from .. import adlist, dnsmasq, firewall, forwards, iface, ipv6, sitefilter, subnet, supervisor, vpnwall
from ..transaction import Transaction
from .base import DeviceRules

# ── hostapd + dnsmasq on a virtual interface ──────────────────────────────────


def hostapd_daemon() -> supervisor.Daemon:
    conf = str(paths.HOSTAPD_CONF)
    return supervisor.Daemon(
        name="hostapd",
        foreground=["hostapd", conf],
        background=["hostapd", "-B", "-P", str(paths.HOSTAPD_PID), conf],
        pidfile=paths.HOSTAPD_PID,
    )


def dnsmasq_daemon() -> supervisor.Daemon:
    conf = f"--conf-file={paths.DNSMASQ_CONF}"
    return supervisor.Daemon(
        name="dnsmasq",
        foreground=["dnsmasq", "--keep-in-foreground", conf],
        background=["dnsmasq", conf, f"--pid-file={paths.DNSMASQ_PID}"],
        pidfile=paths.DNSMASQ_PID,
    )


def share_connection(
    ap: str,
    tx: Transaction,
    state: HotspotState,
    *,
    metered: bool = False,
    isolate: bool = False,
    ipv6: bool = False,
    rules: DeviceRules = DeviceRules(),
) -> None:
    """Address ``ap``, serve DHCP/DNS on it and NAT it to the uplink; records it in ``state``.

    ``metered``: tell Android devices the connection is metered. ``isolate``: don't route
    between devices either (the radio keeps them apart; this closes the way through here).
    ``ipv6``: IPv6 too, if the uplink has it; else a note says why not and devices get IPv4.
    ``rules``: fixed addresses, forwarded ports and blocked sites. What of them can't be done is a note.
    """
    sup = supervisor.get()
    _clean_up_ipv6()  # what a killed IPv6 hotspot left, whether or not this one has IPv6
    fsutil.remove(paths.DNSMASQ_LEASES)
    tx.on_rollback("remove dnsmasq.conf and its leases", _remove_dnsmasq_files)
    net = subnet.pick(subnet.networks_in_use())
    gateway = subnet.addresses(net)[0]
    iface.assign_address(ap, f"{gateway}/{net.prefixlen}")

    fw = firewall.apply(ap, str(net), isolate=isolate)
    tx.on_rollback("remove NAT rules", lambda: firewall.revert(ap, str(net), fw))
    state.subnet = str(net)
    state.gateway = gateway
    state.firewall = fw
    # Before dnsmasq advertises it: devices never get an IPv6 route that leads nowhere.
    v6 = _share_ipv6(ap, tx, state, isolate) if ipv6 else {}
    state.notes.extend(firewall.caveats(ap, fw, ipv6="prefix" in v6))

    state.metered = metered
    fsutil.atomic_write(paths.DNSMASQ_CONF, _dnsmasq_conf(state, rules), label=selinux.DNSMASQ)
    dnsmasq_d = dnsmasq_daemon()
    tx.on_rollback("stop dnsmasq", lambda: sup.stop(dnsmasq_d))  # before: systemd restarts one that fails
    dnsmasq.start(sup, dnsmasq_d, gateway)
    state.supervisor = sup.kind
    tx.on_rollback("stop forwarding ports", forwards.clean_up)
    try:
        forwards.apply(ap, forwarded(state, rules))
    except SetupError as exc:
        state.notes.append(f"No ports are forwarded: {exc.message}")
    tx.on_rollback("stop blocking sites", sitefilter.clean_up)
    try:
        state.notes.extend(block_sites(state, rules))
    except SetupError as exc:
        state.notes.append(f"Devices may still reach blocked sites: {exc.message}")


NO_AD_LIST = "Ads aren't blocked: the ad list isn't downloaded yet (sudo twinfi sites ads on)."


def block_sites(state: HotspotState, rules: DeviceRules) -> List[str]:
    """Send the devices' DNS where the sites are blocked, and by the VPN if they go through one;
    SetupError if it can't be done. Returns what may still be in the way, in words."""
    gateway, network = _addresses(state)
    notes, ipv6 = _open_vpn(state, gateway, network, rules), "prefix" in state.ipv6
    sitefilter.apply(
        state.ap_interface,
        gateway,
        everyone=bool(rules.sites) or (rules.ads and adlist.info() is not None),
        devices=rules.client_sites,
        ipv6=ipv6,
        kind=state.supervisor,
        vpn=vpnwall.dns(),
    )
    vpnwall.settle()
    if rules.ads and adlist.info() is None:
        notes.append(NO_AD_LIST)
    return notes + sitefilter.caveats(state.ap_interface, ipv6)


VPN_NOTE = "VPN: "  # how the notes about it start


def renote(state: HotspotState, notes: List[str]) -> None:
    """Have the notes about the devices' DNS and VPN say what ``notes``, those of :func:`block_sites`, do now."""
    about = (VPN_NOTE, sitefilter.CAVEAT, NO_AD_LIST)
    state.notes = [note for note in state.notes if not note.startswith(about)] + notes


def caveats_hold(state: HotspotState) -> bool:
    """Do the notes have what other rules of this computer mean for the devices' DNS now?"""
    noted = [note for note in state.notes if note.startswith(sitefilter.CAVEAT)]
    return noted == sitefilter.caveats(state.ap_interface, "prefix" in state.ipv6)


def _open_vpn(state: HotspotState, gateway: str, network: str, rules: DeviceRules) -> List[str]:
    """Let the devices that go through the VPN into it, if there are any; a note if they have no internet."""
    if vpnwall.dns() is None:
        return []
    problem = vpnwall.open_up(gateway, network, _blocked(rules), state.supervisor)
    if problem is None:
        return []
    offline = " The devices that go through it have no internet." if not vpnwall.through() else ""
    return [f"{VPN_NOTE}{problem}{offline}"]


def _addresses(state: HotspotState) -> Tuple[str, str]:
    """This computer's address on the hotspot, and the network: NetworkManager's own are looked up."""
    if state.gateway is not None and state.subnet is not None:
        return state.gateway, state.subnet
    shown = shell.out(["ip", "-4", "-o", "addr", "show", "dev", state.ap_interface])
    found = re.search(r"\binet (\S+/\d+)", shown)
    if found is None:
        raise SetupError(f"{state.ap_interface} has no address yet.")
    address = ipaddress.IPv4Interface(found.group(1))
    return str(address.ip), str(address.network)


def follow_vpn(state: HotspotState, tx: Transaction) -> List[str]:
    """Send the devices of NetworkManager's hotspot, which shares the connection by itself, through the
    VPN; notes on what is in the way."""
    state.supervisor = supervisor.get().kind
    tx.on_rollback("stop answering the devices' DNS", sitefilter.clean_up)
    try:
        return block_sites(state, DeviceRules())
    except SetupError as exc:
        return [f"{VPN_NOTE}{exc.message} The devices that go through it have no internet."]


def _blocked(rules: DeviceRules) -> List[str]:
    """dnsmasq's options for the sites that no device reaches."""
    return sitefilter.lines(sites.names([*rules.sites, *(adlist.load() if rules.ads else [])]))


def _dnsmasq_conf(state: HotspotState, rules: DeviceRules) -> str:
    """dnsmasq's configuration for the hotspot of ``state``, once it has its addresses."""
    assert state.subnet is not None and state.gateway is not None
    _, dhcp_start, dhcp_end = subnet.addresses(ipaddress.IPv4Network(state.subnet))
    return dnsmasq.render(
        dnsmasq.DnsmasqConfig(
            state.ap_interface,
            state.gateway,
            dhcp_start,
            dhcp_end,
            str(paths.DNSMASQ_LEASES),
            dnsmasq.host_search_domains(),
            metered=state.metered,
            fixed=subnet.fixed(state.subnet, rules.addresses),
            blocked=_blocked(rules),
            ipv6_prefix=state.ipv6.get("prefix"),
            ipv6_gateway=state.ipv6.get("gateway"),
        )
    )


def forwarded(state: HotspotState, rules: DeviceRules) -> List[ForwardJson]:
    """The port_forwards ``ports`` with their devices' addresses; those to a device without a fixed one are left out."""
    fixed = subnet.fixed(state.subnet, rules.addresses) if state.subnet else {}
    found: List[ForwardJson] = []
    for outside, inside in sorted(rules.ports.items()):
        port, _, protocol = outside.partition("/")
        mac, _, to_port = inside.partition("/")
        if mac in fixed:
            found.append({"port": int(port), "protocol": protocol, "address": fixed[mac], "to_port": int(to_port)})
    return found


def update_dnsmasq(state: HotspotState, rules: DeviceRules) -> bool:
    """Bring the running dnsmasq in line with the settings; True if that restarted it. It keeps the
    devices' leases, and they stay connected."""
    conf, daemon, sup = _dnsmasq_conf(state, rules), dnsmasq_daemon(), supervisor.get(state.supervisor)
    try:
        if paths.DNSMASQ_CONF.read_text(encoding="utf-8") == conf and sup.running(daemon):
            return False
    except OSError:
        pass  # gone: written again
    fsutil.atomic_write(paths.DNSMASQ_CONF, conf, label=selinux.DNSMASQ)
    sup.stop(daemon)
    assert state.subnet is not None and state.gateway is not None
    _free_leases(subnet.fixed(state.subnet, rules.addresses))
    dnsmasq.start(sup, daemon, state.gateway)
    return True


def _free_leases(fixed: Mapping[str, str]) -> None:
    """Forget the leases other devices have on the addresses in ``fixed``, or dnsmasq keeps those for them."""
    owners = {address: mac for mac, address in fixed.items()}
    try:
        leases = paths.DNSMASQ_LEASES.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return  # none yet

    def taken(line: str) -> bool:
        fields = line.split()  # expiry, MAC, address, ...
        return len(fields) > 2 and owners.get(fields[2], fields[1].lower()) != fields[1].lower()

    kept = [line for line in leases if not taken(line)]
    if len(kept) < len(leases):
        with open(paths.DNSMASQ_LEASES, "w", encoding="utf-8") as f:  # in place: dnsmasq's user owns it
            f.writelines(kept)


def _clean_up_ipv6() -> None:
    ipv6.clean_up()


def _share_ipv6(ap: str, tx: Transaction, state: HotspotState, isolate: bool) -> Ipv6Record:
    """IPv6 for devices, or {} and a note: the hotspot runs with IPv4 all the same."""
    if not ipv6.uplinks():
        state.notes.append("This computer's connection has no IPv6, so devices get IPv4 only (ipv6=yes).")
        return {}
    try:
        record = ipv6.share(ap, ipv6.machine_prefix(), isolate=isolate)
    except SetupError as exc:
        state.notes.append(f"Devices get IPv4 only: IPv6 couldn't be set up ({exc.message}).")
        return {}
    tx.on_rollback("remove IPv6 sharing", lambda: ipv6.unshare(ap, record))
    state.ipv6 = record
    return record


def _remove_dnsmasq_files() -> None:
    for path in (paths.DNSMASQ_CONF, paths.DNSMASQ_LEASES):
        fsutil.remove(path)


def clean_up() -> None:
    """Stop the dnsmasq a start that was killed before it saved its state left running, and
    remove the ports it forwarded and the sites it blocked; never fails."""
    forwards.clean_up()
    sitefilter.clean_up()
    supervisor.stop_left_behind(dnsmasq_daemon())
    _remove_dnsmasq_files()


def unshare_connection(state: HotspotState) -> None:
    forwards.clean_up()
    sitefilter.clean_up()
    ipv6.unshare(state.ap_interface, state.ipv6)
    if state.subnet:
        firewall.revert(state.ap_interface, state.subnet, state.firewall)
    supervisor.get(state.supervisor).stop(dnsmasq_daemon())
    _remove_dnsmasq_files()
