"""What every strategy shares: the start context and the :class:`Strategy` interface."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Mapping, Optional, Sequence

from ...config.groups import with_groups
from ...core.errors import HardwareError, SetupError
from ...hw.capability import HardwareCapability
from ...hw.interfaces import WifiInterface
from ...schema import Settings
from ...state import HotspotState
from .. import iface, radio, vpnwall
from ..channels import Channel
from ..radio import RadioMode
from ..transaction import Transaction

# No new attempt with faster settings later than this into a start: each can
# take seconds to fail, and the other methods still have to get their turn.
FAST_ATTEMPTS_SECONDS = 15.0


@dataclass(frozen=True)
class DeviceRules:
    """The profile's settings that need twinfi's own DHCP and DNS (hostapd and p2p)."""

    addresses: Mapping[str, int] = field(default_factory=dict)  # client_addresses
    ports: Mapping[str, str] = field(default_factory=dict)  # port_forwards
    ads: bool = False  # block_ads
    sites: Sequence[str] = ()  # blocked_sites
    client_sites: Mapping[str, Sequence[str]] = field(default_factory=dict)  # client_blocked_sites

    @classmethod
    def of(cls, settings: Settings) -> DeviceRules:
        settings = with_groups(settings)
        return cls(
            settings["client_addresses"] or {},
            settings["port_forwards"] or {},
            settings["block_ads"],
            settings["blocked_sites"] or (),
            settings["client_blocked_sites"] or {},
        )


@dataclass(frozen=True)
class VpnChoice:
    """The VPN that devices go through (net/vpnwall.py)."""

    setting: str  # "auto" or its interface
    devices: Optional[Sequence[str]] = None  # None: all

    @classmethod
    def of(cls, settings: Settings) -> Optional[VpnChoice]:
        return cls(settings["vpn"], settings["vpn_devices"]) if settings["vpn"] is not None else None


@dataclass
class StartContext:
    base: WifiInterface
    capability: HardwareCapability
    ssid: str
    password: str
    channel: Channel
    country: Optional[str]
    sta_ssid: Optional[str]
    allow_disconnect: bool
    sta_channel_usable: bool = True  # False: the AP can't share the WiFi's channel
    hidden: bool = False
    allowed_macs: List[str] = field(default_factory=list)
    blocked: List[str] = field(default_factory=list)  # the profile's blocked_macs
    channel_problem: Optional[HardwareError] = None  # why the WiFi's channel can't host, if it can't
    notes: List[str] = field(default_factory=list)  # decisions explained for the user, see HotspotState.notes
    sta_channel: Optional[Channel] = None  # the WiFi connection's channel, if connected
    width: str = "auto"  # the profile's width setting
    security: str = "auto"  # the profile's security setting
    metered: bool = False  # tell Android devices the connection is metered
    isolate: bool = False  # keep devices from reaching each other
    ipv6: bool = False  # give devices IPv6 too (hostapd and p2p; NetworkManager notes it can't)
    rules: DeviceRules = field(default_factory=DeviceRules)  # addresses, ports and sites (likewise)
    people: Mapping[str, str] = field(default_factory=dict)  # name -> password of their own (hostapd)
    vpn: Optional[VpnChoice] = None  # devices reach the internet through it, or not at all
    fast_until: float = field(default_factory=lambda: time.monotonic() + FAST_ATTEMPTS_SECONDS)

    def radio_modes(self, method: str) -> List[RadioMode]:
        """Channel widths and Wi-Fi generations to try with ``method``, best first."""
        if not radio.go_fast(self.width, method, self.capability.driver):
            return [radio.BASIC]
        return self._supported_modes()

    def keep_to_vpn(self, ap: str) -> None:
        """Before devices can join ``ap``: those that go through the VPN get no other way out. SetupError if
        that can't be had: there is no hotspot then. Whoever runs the strategy takes it back, after all else."""
        if self.vpn is not None:
            vpnwall.close(ap, self.vpn.setting, self.vpn.devices)

    def speed_held_back(self, method: str) -> bool:
        """Could the card go faster, if "auto" didn't wait for proof that it works?"""
        return (
            self.width == "auto"
            and not radio.go_fast(self.width, method, self.capability.driver)
            and len(self._supported_modes()) > 1
        )

    def _supported_modes(self) -> List[RadioMode]:
        cap = self.capability
        return radio.modes(self.channel, cap.bands.get(self.channel.band), cap.ap_frequencies)


HELD_BACK_NOTE = (
    "Your card may support a faster hotspot, but that isn't tested on this setup yet. To try it, set width to wide."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def require_wifis_channel(ctx: StartContext, ap: str, mode: RadioMode) -> None:
    """Refuse a wide hotspot that left the WiFi's channel, if it was meant to share it.

    wpa_supplicant and hostapd may swap the halves of a 40 MHz or wider channel
    when a neighbour uses the other one.
    """
    if mode.width > 20 and ctx.sta_channel == ctx.channel:
        number, _ = iface.current_channel(ap)
        if number not in (None, ctx.channel.number):
            raise SetupError(f"The hotspot was moved off the WiFi's channel, to {number}.")


class Strategy(ABC):
    name: str = ""
    description: str = ""
    keeps_wifi: bool = True

    @abstractmethod
    def unavailable(self, ctx: StartContext) -> Optional[str]:
        """Why this strategy can't be used here, or None if it can."""

    @abstractmethod
    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        """Bring the hotspot up, registering an undo step on ``tx`` after every change."""

    @abstractmethod
    def stop(self, state: HotspotState) -> None:
        """Best-effort teardown; must tolerate partially-gone resources."""

    def daemons_running(self, state: HotspotState) -> bool:
        """Whether the programs twinfi started for ``state`` still run.

        True unless a strategy starts programs of its own: NetworkManager's
        hotspots are NetworkManager's to keep up.
        """
        return True

    def _base_state(self, ctx: StartContext, ap_iface: str, mode: RadioMode, wifi6: bool = False) -> HotspotState:
        number, width = iface.current_channel(ap_iface)
        speed = ([f"{width} MHz wide channel"] if width else []) + (["Wi-Fi 6"] if wifi6 else [])
        notes = [f"Speed: {', '.join(speed)}."] if speed else []
        if number is not None and number != ctx.channel.number:
            notes.insert(
                0, f"The hotspot was moved from channel {ctx.channel.number} to {number} to avoid a neighbour."
            )
        if ctx.speed_held_back(self.name):
            notes.append(HELD_BACK_NOTE)
        return HotspotState(
            method=self.name,
            base_interface=ctx.base.name,
            ap_interface=ap_iface,
            ssid=ctx.ssid,
            channel=number or ctx.channel.number,
            band=ctx.channel.band,
            same_channel_required=ctx.capability.same_channel_required,
            # Only a hotspot that keeps WiFi up has a connection for the watcher to follow.
            sta_ssid_at_start=ctx.sta_ssid if self.keeps_wifi else None,
            started_at=_now(),
            width=width,
            fast=mode != radio.BASIC,
            metered=ctx.metered,
            isolated=ctx.isolate,
            notes=notes,
        )
