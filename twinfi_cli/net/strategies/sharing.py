"""Sharing the uplink with a hotspot's clients: addresses, DHCP/DNS (dnsmasq) and NAT."""

from __future__ import annotations

from ...core import fsutil, paths
from ...core.errors import SetupError
from ...schema import Ipv6Record
from ...state import HotspotState
from .. import dnsmasq, firewall, iface, ipv6, subnet, supervisor
from ..transaction import Transaction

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
) -> None:
    """Address ``ap``, serve DHCP/DNS on it and NAT it to the uplink; records it in ``state``.

    ``metered``: tell Android devices the connection is metered. ``isolate``: don't route
    between devices either (the radio keeps them apart; this closes the way through here).
    ``ipv6``: IPv6 too, if the uplink has it; else a note says why not and devices get IPv4.
    """
    sup = supervisor.get()
    _clean_up_ipv6()  # what a killed IPv6 hotspot left, whether or not this one has IPv6
    fsutil.remove(paths.DNSMASQ_LEASES)
    tx.on_rollback("remove dnsmasq.conf and its leases", _remove_dnsmasq_files)
    net = subnet.pick(subnet.networks_in_use())
    gateway, dhcp_start, dhcp_end = subnet.addresses(net)
    iface.assign_address(ap, f"{gateway}/{net.prefixlen}")

    fw = firewall.apply(ap, str(net), isolate=isolate)
    tx.on_rollback("remove NAT rules", lambda: firewall.revert(ap, str(net), fw))
    state.subnet = str(net)
    state.gateway = gateway
    state.firewall = fw
    # Before dnsmasq advertises it: devices never get an IPv6 route that leads nowhere.
    v6 = _share_ipv6(ap, tx, state, isolate) if ipv6 else {}
    state.notes.extend(firewall.caveats(ap, fw, ipv6="prefix" in v6))

    fsutil.atomic_write(
        paths.DNSMASQ_CONF,
        dnsmasq.render(
            dnsmasq.DnsmasqConfig(
                ap,
                gateway,
                dhcp_start,
                dhcp_end,
                str(paths.DNSMASQ_LEASES),
                dnsmasq.host_search_domains(),
                metered=metered,
                ipv6_prefix=v6.get("prefix"),
                ipv6_gateway=v6.get("gateway"),
            )
        ),
    )
    dnsmasq_d = dnsmasq_daemon()
    sup.start(dnsmasq_d)
    tx.on_rollback("stop dnsmasq", lambda: sup.stop(dnsmasq_d))
    state.supervisor = sup.kind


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
    """Stop the dnsmasq a start that was killed before it saved its state left running; never fails."""
    supervisor.stop_left_behind(dnsmasq_daemon())
    _remove_dnsmasq_files()


def unshare_connection(state: HotspotState) -> None:
    ipv6.unshare(state.ap_interface, state.ipv6)
    if state.subnet:
        firewall.revert(state.ap_interface, state.subnet, state.firewall)
    supervisor.get(state.supervisor).stop(dnsmasq_daemon())
    _remove_dnsmasq_files()
