"""A Wi-Fi Direct group owner on a channel of its own (see docs/wifi-direct.md)."""

from __future__ import annotations

import time
from typing import Dict, Optional, Set

from ...core import output, paths, shell
from ...core.errors import SetupError
from ...hw.interfaces import parse_iw_dev
from ...state import HotspotState
from .. import iface, nm, radio, supervisor, wpa
from ..radio import RadioMode
from ..transaction import Transaction
from .base import StartContext, Strategy, require_wifis_channel
from .sharing import dnsmasq_daemon, share_connection, unshare_connection


def _group_interfaces(phy: Optional[str]) -> Dict[str, Optional[str]]:
    """Wi-Fi Direct group owner interfaces on ``phy``: name -> SSID (None until it beacons)."""
    found = parse_iw_dev(shell.out(["iw", "dev"]))
    return {i.name: i.connected_ssid for i in found if i.iftype == "P2P-GO" and (phy is None or i.phy == phy)}


def _wait_for_group(phy: Optional[str], before: Set[str], timeout: float = 15.0) -> Optional[str]:
    deadline = time.monotonic() + timeout
    while True:
        for name, ssid in _group_interfaces(phy).items():
            if name not in before and ssid:
                return name
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def clean_up(ap: str) -> None:
    """Take down the group ``ap`` of a start that was killed before it saved its state; never fails."""
    found = parse_iw_dev(shell.out(["iw", "dev"]))
    group = next((i for i in found if i.name == ap and i.iftype == "P2P-GO"), None)
    if group is None:
        return
    for card in found:
        supplicant = wpa.connect(card.name) if card.phy == group.phy and card.iftype == "managed" else None
        if supplicant is not None and supplicant.remove_group(ap) and group.connected_ssid:
            for network in supplicant.persistent_groups(group.connected_ssid):
                supplicant.remove_network(network)
    if iface.exists(ap):
        iface.delete(ap)


class P2pStrategy(Strategy):
    """What Windows' Mobile Hotspot does: the hotspot gets a channel of its own.

    Used when the WiFi connection's channel can't host an AP (DFS, or "no IR"
    on the card) on cards that pin an AP to that channel but let a Wi-Fi
    Direct group owner use another one. The radio switches between the two
    channels, so the hotspot and the WiFi share its airtime.
    """

    name = "p2p"
    description = "Wi-Fi Direct group on its own channel (keeps WiFi, shares the radio's speed)"

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        if ctx.allowed_macs:
            return "Wi-Fi Direct can't limit which devices join (allowed_macs needs hostapd)"
        if ctx.isolate:
            return "Wi-Fi Direct can't keep devices apart (isolate needs hostapd or NetworkManager)"
        if not ctx.capability.p2p_go_own_channel:
            return "the card can't run a Wi-Fi Direct group on a channel of its own"
        if not shell.have("dnsmasq"):
            return "dnsmasq not installed"
        if wpa.connect(ctx.base.name) is None:
            return wpa.missing_reason(ctx.base.name)
        return None

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        paths.ensure_run_dir()
        phy = ctx.base.phy
        supplicant = wpa.connect(ctx.base.name)
        if supplicant is None:
            raise SetupError(wpa.missing_reason(ctx.base.name))
        output.dbg("Reaching wpa_supplicant", backend=supplicant.kind)
        before = set(_group_interfaces(phy))

        network = supplicant.add_group_network(ctx.ssid, ctx.password, ctx.hidden)
        tx.on_rollback("forget the Wi-Fi Direct network", lambda: supplicant.forget(network, ctx.ssid))

        def remove_groups() -> None:
            for name in set(_group_interfaces(phy)) - before:
                supplicant.remove_group(name)
                if iface.exists(name):
                    iface.delete(name)

        tx.on_rollback("stop the Wi-Fi Direct group", remove_groups)

        def run_group(mode: RadioMode) -> str:
            remove_groups()  # left by a previous attempt
            supplicant.start_group(network, ctx.channel.freq, mode)
            name = _wait_for_group(phy, before)
            if name is None:
                raise SetupError(f"wpa_supplicant didn't start the Wi-Fi Direct group on channel {ctx.channel.number}.")
            require_wifis_channel(ctx, name, mode)
            return name

        modes = ctx.radio_modes(self.name) if supplicant.takes_radio_mode else [radio.BASIC]
        mode, ap = radio.first_working(modes, run_group, ctx.fast_until)
        ctx.keep_to_vpn(ap)  # its name is known only now, but devices have no address yet
        nm.set_managed(ap, False)  # NetworkManager must not run DHCP or a hotspot of its own on it

        state = self._base_state(ctx, ap, mode)
        # The group keeps its channel wherever the WiFi goes: nothing to follow.
        state.same_channel_required = False
        state.p2p_backend = supplicant.kind
        state.p2p_network = network
        share_connection(ap, tx, state, metered=ctx.metered, ipv6=ctx.ipv6, rules=ctx.rules)
        if ctx.sta_ssid and ctx.sta_channel != ctx.channel:
            state.notes.append(
                f"Wi-Fi Direct: the card switches between the hotspot's channel and your WiFi's "
                f"('{ctx.sta_ssid}'), so they share its speed."
            )
        return state

    def stop(self, state: HotspotState) -> None:
        unshare_connection(state)
        supplicant = wpa.connect(state.base_interface, state.p2p_backend)
        if supplicant is not None:
            supplicant.remove_group(state.ap_interface)
        if iface.exists(state.ap_interface):
            iface.delete(state.ap_interface)  # wpa_supplicant gone or refused: remove it ourselves
        if supplicant is not None and state.p2p_network is not None:
            supplicant.forget(state.p2p_network, state.ssid)

    def daemons_running(self, state: HotspotState) -> bool:
        return supervisor.get(state.supervisor).running(dnsmasq_daemon())
