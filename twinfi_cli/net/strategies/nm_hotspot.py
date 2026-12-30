"""NetworkManager's own hotspot, on a virtual interface or on the WiFi card itself."""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from ...core import shell
from ...core.errors import SetupError
from ...state import HotspotState
from .. import firewall, iface, nm, radio
from ..radio import RadioMode
from ..transaction import Transaction
from . import sharing
from .base import DeviceRules, StartContext, Strategy, require_wifis_channel

logger = logging.getLogger(__name__)


def clean_up(ap: Optional[str]) -> None:
    """Take down the hotspot of a start that was killed before it saved its state, as twinfi's own connection
    names it, or the VPN's rules do (``ap``); never fails."""
    left = nm.installed_on()
    if left is None and ap is None:
        return
    nm.down()
    nm.remove_connection()
    for name in {left, ap}:
        if name is not None and name.endswith("_ap") and iface.exists(name):
            iface.delete(name)


class _NmStrategy(Strategy):
    virtual = True

    @staticmethod
    def _unsupported(ctx: StartContext) -> Optional[str]:
        # NetworkManager has no MAC filter for hotspots; never run one open to all.
        if ctx.allowed_macs:
            return "NetworkManager can't limit which devices join (allowed_macs needs hostapd)"
        if ctx.isolate and not nm.has_ap_isolation():
            return "this NetworkManager can't keep devices apart (isolate needs version 1.28, or hostapd)"
        return None

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        ctx.keep_to_vpn(iface.ap_name(ctx.base.name) if self.virtual else ctx.base.name)
        if self.virtual:
            ap, mac = iface.create_virtual_ap(ctx.base.name)
            tx.on_rollback(f"delete {ap}", lambda: iface.delete(ap))
            nm.set_managed(ap, True)
            if not nm.wait_until_available(ap):
                logger.warning("NetworkManager hasn't adopted %s yet; trying anyway.", ap)
        else:
            ap, mac = ctx.base.name, None
        # NetworkManager only takes a width; it decides about Wi-Fi 6 itself.
        width = ctx.radio_modes(self.name)[0].width
        modes = [RadioMode(width=width), radio.BASIC] if width > 20 else [radio.BASIC]
        forwarded = firewall.remember_forwarding(ap)
        tx.on_rollback("restore IPv4 forwarding", lambda: firewall.revert(ap, "", forwarded))
        connection_uuid = str(uuid.uuid4())  # the same for every attempt: they replace each other
        tx.on_rollback("delete NM connection", nm.remove_connection)

        def activate(mode: RadioMode) -> None:
            nm.install_connection(
                nm.render_keyfile(
                    interface=ap,
                    ssid=ctx.ssid,
                    password=ctx.password,
                    channel=ctx.channel,
                    cloned_mac=mac,
                    connection_uuid=connection_uuid,
                    hidden=ctx.hidden,
                    width=mode.width,
                    metered=ctx.metered,
                    isolate=ctx.isolate,
                )
            )
            basic = mode == radio.BASIC
            nm.up(timeout=30 if basic else 10)
            if not iface.wait_for_broadcast(ap, timeout=10 if basic else 5):
                raise SetupError(f"NetworkManager reported success but {ap} is not broadcasting.")
            require_wifis_channel(ctx, ap, mode)

        tx.on_rollback("deactivate NM connection", nm.down)
        mode, _ = radio.first_working(modes, activate, ctx.fast_until)

        state = self._base_state(ctx, ap, mode)
        state.connection_id = nm.CONNECTION_ID
        state.firewall = forwarded
        if ctx.ipv6:  # NetworkManager shares IPv6 only with a prefix delegated by the network
            state.notes.append("IPv6 for devices needs hostapd mode (method=hostapd): devices get IPv4 only.")
        if ctx.vpn is not None:
            state.notes.extend(sharing.follow_vpn(state, tx))
        if ctx.rules != DeviceRules():
            state.notes.append(
                "Blocked sites, fixed addresses and forwarded ports need hostapd or Wi-Fi Direct (method): none now."
            )
        return state

    def stop(self, state: HotspotState) -> None:
        nm.down()
        nm.remove_connection()
        firewall.revert(state.ap_interface, "", state.firewall)
        if self.virtual and state.ap_interface != state.base_interface and iface.exists(state.ap_interface):
            iface.delete(state.ap_interface)


class NmVirtualStrategy(_NmStrategy):
    name = "nmcli"
    description = "NetworkManager shared connection on a virtual interface (keeps WiFi)"

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        if self._unsupported(ctx):
            return self._unsupported(ctx)
        if not ctx.capability.ap_sta:
            return "the radio cannot run an AP and a WiFi connection at the same time"
        if not ctx.sta_channel_usable:
            return "the WiFi connection's channel can't host a hotspot on this card"
        if not shell.have("nmcli"):
            return "NetworkManager (nmcli) not installed"
        if not ctx.capability.two_stations:
            return nm.ONE_STATION
        return None


class NmSingleStrategy(_NmStrategy):
    name = "nmcli-single"
    description = "NetworkManager hotspot on the WiFi interface itself (disconnects WiFi)"
    keeps_wifi = False
    virtual = False

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        if self._unsupported(ctx):
            return self._unsupported(ctx)
        if not ctx.capability.supports_ap:
            return "the WiFi card does not support AP mode"
        if not shell.have("nmcli"):
            return "NetworkManager (nmcli) not installed"
        if ctx.sta_ssid and not ctx.allow_disconnect:
            return f"it would disconnect you from '{ctx.sta_ssid}' (pass --allow-disconnect to accept)"
        return None
