"""Sharing the uplink with a hotspot's clients: addresses, DHCP/DNS (dnsmasq) and NAT."""

from __future__ import annotations

from ...core import fsutil, paths
from ...state import HotspotState
from .. import dnsmasq, firewall, iface, subnet, supervisor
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
    ap: str, tx: Transaction, state: HotspotState, *, metered: bool = False, isolate: bool = False
) -> None:
    """Address ``ap``, serve DHCP/DNS on it and NAT it to the uplink; records it in ``state``.

    ``metered``: tell Android devices the connection is metered. ``isolate``: don't route
    between devices either (the radio keeps them apart; this closes the way through here).
    """
    sup = supervisor.get()
    net = subnet.pick(subnet.networks_in_use())
    gateway, dhcp_start, dhcp_end = subnet.addresses(net)
    iface.assign_address(ap, f"{gateway}/{net.prefixlen}")

    fsutil.remove(paths.DNSMASQ_LEASES)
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
            )
        ),
    )
    tx.on_rollback("remove dnsmasq.conf and its leases", _remove_dnsmasq_files)
    dnsmasq_d = dnsmasq_daemon()
    sup.start(dnsmasq_d)
    tx.on_rollback("stop dnsmasq", lambda: sup.stop(dnsmasq_d))

    fw = firewall.apply(ap, str(net), isolate=isolate)
    tx.on_rollback("remove NAT rules", lambda: firewall.revert(ap, str(net), fw))

    state.subnet = str(net)
    state.gateway = gateway
    state.supervisor = sup.kind
    state.firewall = fw
    state.notes.extend(firewall.caveats(ap, fw))


def _remove_dnsmasq_files() -> None:
    for path in (paths.DNSMASQ_CONF, paths.DNSMASQ_LEASES):
        fsutil.remove(path)


def unshare_connection(state: HotspotState) -> None:
    if state.subnet:
        firewall.revert(state.ap_interface, state.subnet, state.firewall)
    supervisor.get(state.supervisor).stop(dnsmasq_daemon())
    _remove_dnsmasq_files()
