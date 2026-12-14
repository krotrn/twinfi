"""Ways of bringing a hotspot up, tried in order of preference.

Each strategy:

* says up front whether it can run (``unavailable`` returns a reason or None);
* builds the hotspot inside a :class:`Transaction`, so a failure part-way
  leaves nothing behind;
* returns a :class:`HotspotState` holding everything ``stop`` needs.

To add a strategy, subclass :class:`Strategy`, implement the three methods
and register it in ``STRATEGIES``.
"""

from __future__ import annotations

import logging
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set

from ..core import fsutil, output, paths, shell
from ..core.errors import HardwareError, SetupError, UsageError
from ..hw.capability import HardwareCapability
from ..hw.interfaces import WifiInterface, parse_iw_dev
from ..state import HotspotState
from . import dnsmasq, firewall, hostapd, iface, nm, radio, subnet, supervisor, wpa
from .channels import Channel
from .radio import RadioMode
from .transaction import Transaction

logger = logging.getLogger(__name__)

# No new attempt with faster settings later than this into a start: each can
# take seconds to fail, and the other methods still have to get their turn.
FAST_ATTEMPTS_SECONDS = 15.0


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
    fast_until: float = field(default_factory=lambda: time.monotonic() + FAST_ATTEMPTS_SECONDS)

    def radio_modes(self, method: str) -> List[RadioMode]:
        """Channel widths and Wi-Fi generations to try with ``method``, best first."""
        if not radio.go_fast(self.width, method, self.capability.driver):
            return [radio.BASIC]
        return self._supported_modes()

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

    def _base_state(self, ctx: StartContext, ap_iface: str, mode: RadioMode, wifi6: bool = False) -> HotspotState:
        number, width = iface.current_channel(ap_iface)
        speed = ([f"{width} MHz wide channel"] if width else []) + (["Wi-Fi 6"] if wifi6 else [])
        notes = [f"Speed: {', '.join(speed)}."] if speed else []
        if number is not None and number != ctx.channel.number:
            notes.insert(
                0, f"The hotspot was moved from channel {ctx.channel.number} to {number} to avoid a neighbour."
            )
        if ctx.speed_held_back(self.name):
            notes.append(
                "Your card may support a faster hotspot, but that isn't tested on this setup yet. "
                "To try it, set width to wide."
            )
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
            notes=notes,
        )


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


def share_connection(ap: str, tx: Transaction, state: HotspotState) -> None:
    """Address ``ap``, serve DHCP/DNS on it and NAT it to the uplink; records it in ``state``."""
    sup = supervisor.get()
    net = subnet.pick(subnet.networks_in_use())
    gateway, dhcp_start, dhcp_end = subnet.addresses(net)
    iface.assign_address(ap, f"{gateway}/{net.prefixlen}")

    fsutil.remove(paths.DNSMASQ_LEASES)
    fsutil.atomic_write(
        paths.DNSMASQ_CONF,
        dnsmasq.render(
            dnsmasq.DnsmasqConfig(
                ap, gateway, dhcp_start, dhcp_end, str(paths.DNSMASQ_LEASES), dnsmasq.host_search_domains()
            )
        ),
    )
    tx.on_rollback("remove dnsmasq.conf and its leases", _remove_dnsmasq_files)
    dnsmasq_d = dnsmasq_daemon()
    sup.start(dnsmasq_d)
    tx.on_rollback("stop dnsmasq", lambda: sup.stop(dnsmasq_d))

    fw = firewall.apply(ap, str(net))
    tx.on_rollback("remove NAT rules", lambda: firewall.revert(ap, str(net), fw))

    state.subnet = str(net)
    state.gateway = gateway
    state.supervisor = sup.kind
    state.firewall = fw
    state.notes.extend(firewall.caveats(ap, fw))


def _remove_acl_files() -> None:
    for path in (paths.HOSTAPD_ACCEPT, paths.HOSTAPD_DENY):
        fsutil.remove(path)


def _remove_dnsmasq_files() -> None:
    for path in (paths.DNSMASQ_CONF, paths.DNSMASQ_LEASES):
        fsutil.remove(path)


def unshare_connection(state: HotspotState) -> None:
    if state.subnet:
        firewall.revert(state.ap_interface, state.subnet, state.firewall)
    supervisor.get(state.supervisor).stop(dnsmasq_daemon())
    _remove_dnsmasq_files()


def _security_note(ctx: StartContext, offered_wpa3: bool, wpa3: bool) -> Optional[str]:
    if wpa3:
        return "Security: WPA2 and WPA3; each device uses the best one it supports."
    if offered_wpa3:
        return (
            "Security: WPA2 only. hostapd didn't start with WPA3 offered on this card; "
            "set security to wpa2 to skip that attempt."
        )
    if ctx.security == "auto":
        return "Security: WPA2 only. WPA3 needs a password; a 64-digit hex key works with WPA2 only."
    return None


class HostapdStrategy(Strategy):
    name = "hostapd"
    description = "hostapd + dnsmasq on a virtual interface (keeps WiFi, client management)"

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        if not ctx.capability.ap_sta:
            return "the radio cannot run an AP and a WiFi connection at the same time"
        if not ctx.sta_channel_usable:
            return "the WiFi connection's channel can't host a hotspot on this card"
        missing = [b for b in ("hostapd", "dnsmasq") if not shell.have(b)]
        if missing:
            return f"{' and '.join(missing)} not installed"
        return None

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        paths.ensure_run_dir()
        sup = supervisor.get()

        nm.keep_away(iface.ap_name(ctx.base.name))
        tx.on_rollback("let NetworkManager manage the interface again", nm.release)
        ap, _mac = iface.create_virtual_ap(ctx.base.name)
        tx.on_rollback(f"delete {ap}", lambda: iface.delete(ap))
        nm.set_managed(ap, False)

        # The deny file exists even when empty, so devices blocked while the hotspot
        # runs stay blocked if systemd restarts a crashed hostapd.
        hostapd.write_acl_files(ctx.allowed_macs, ctx.blocked)
        tx.on_rollback("remove the MAC lists", _remove_acl_files)
        accept_file = str(paths.HOSTAPD_ACCEPT) if ctx.allowed_macs else None
        deny_file = str(paths.HOSTAPD_DENY)
        cfg = hostapd.HostapdConfig(
            ap,
            ctx.ssid,
            ctx.password,
            ctx.channel,
            ctx.country,
            str(paths.HOSTAPD_CTRL_DIR),
            ctx.hidden,
            accept_file,
            deny_file,
            wpa3=ctx.security == "auto" and hostapd.can_offer_wpa3(ctx.password),
        )
        hostapd_d = hostapd_daemon()
        tx.on_rollback("remove hostapd.conf", lambda: fsutil.remove(paths.HOSTAPD_CONF))
        tx.on_rollback("stop hostapd", lambda: sup.stop(hostapd_d))

        def run_hostapd(mode: RadioMode) -> None:
            fsutil.atomic_write(paths.HOSTAPD_CONF, hostapd.render(replace(cfg, mode=mode)), mode=0o600)
            sup.start(hostapd_d)  # replaces the one from a previous attempt
            if mode == radio.BASIC and cfg.wpa3 and sup.kind == "systemd":
                # A hostapd that can't do WPA3 exits at once, but systemd-run returned
                # before it read its config: stop waiting when it does, then try WPA2.
                enabled = hostapd.wait_enabled(ap, alive=lambda: sup.running(hostapd_d))
            elif mode == radio.BASIC:
                enabled = hostapd.wait_enabled(ap)
            else:
                enabled = hostapd.wait_enabled(ap, timeout=5, alive=lambda: sup.running(hostapd_d))
            if not enabled:
                logs = sup.logs(hostapd_d)
                raise SetupError(
                    f"hostapd did not start broadcasting on {ap}.",
                    hints=logs.splitlines()[-4:] if logs else ["Run with TWINFI_DEBUG=1 for details."],
                )
            # On a 40 MHz or wider channel hostapd may swap its halves to match a
            # neighbour, which would take the hotspot off the WiFi's channel.
            if mode.width > 20 and hostapd.current_channel(ap) not in (None, ctx.channel.number):
                raise SetupError("hostapd moved the hotspot to another channel.")

        modes = ctx.radio_modes(self.name)
        offered_wpa3 = cfg.wpa3
        try:
            mode, _ = radio.first_working(modes, run_hostapd, ctx.fast_until)
        except SetupError as exc:
            # A hostapd that can't do WPA3 exits at once. One still running never
            # came up for another reason (e.g. NetworkManager holds the interface),
            # and a WPA2 attempt would only delay the next method.
            if not cfg.wpa3 or sup.running(hostapd_d):
                raise
            # Some cards, drivers or hostapd builds can't do WPA3 (SAE) as an access
            # point. Rather than no hotspot, one with WPA2 only, the most compatible way.
            output.dbg("hostapd failed with WPA3 offered; trying WPA2 only", reason=exc.message)
            cfg = replace(cfg, wpa3=False)
            mode = modes[-1]
            run_hostapd(mode)
        state = self._base_state(ctx, ap, mode, wifi6=mode.ax)
        state.security = "wpa2/wpa3" if cfg.wpa3 else "wpa2"
        note = _security_note(ctx, offered_wpa3, cfg.wpa3)
        if note:
            state.notes.append(note)
        share_connection(ap, tx, state)
        state.allowed_macs = list(ctx.allowed_macs)
        state.blocked = list(ctx.blocked)
        return state

    def stop(self, state: HotspotState) -> None:
        unshare_connection(state)
        supervisor.get(state.supervisor).stop(hostapd_daemon())
        if iface.exists(state.ap_interface):
            iface.delete(state.ap_interface)
        for path in (paths.HOSTAPD_CONF, paths.HOSTAPD_ACCEPT, paths.HOSTAPD_DENY):
            fsutil.remove(path)
        nm.release()

    @staticmethod
    def daemons_running(state: HotspotState) -> bool:
        return supervisor.get(state.supervisor).running(hostapd_daemon())


# ── Wi-Fi Direct group owner on its own channel ───────────────────────────────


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
        if ctx.blocked:
            return "Wi-Fi Direct can't keep devices out (blocked_macs needs hostapd)"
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
        nm.set_managed(ap, False)  # NetworkManager must not run DHCP or a hotspot of its own on it

        state = self._base_state(ctx, ap, mode)
        # The group keeps its channel wherever the WiFi goes: nothing to follow.
        state.same_channel_required = False
        state.p2p_backend = supplicant.kind
        state.p2p_network = network
        share_connection(ap, tx, state)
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

    @staticmethod
    def daemons_running(state: HotspotState) -> bool:
        return supervisor.get(state.supervisor).running(dnsmasq_daemon())


# ── NetworkManager ────────────────────────────────────────────────────────────


class _NmStrategy(Strategy):
    virtual = True

    @staticmethod
    def _unsupported(ctx: StartContext) -> Optional[str]:
        # NetworkManager has no MAC filter for hotspots; never run one open to all.
        if ctx.allowed_macs:
            return "NetworkManager can't limit which devices join (allowed_macs needs hostapd)"
        if ctx.blocked:
            return "NetworkManager can't keep devices out (blocked_macs needs hostapd)"
        return None

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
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
        return state

    def stop(self, state: HotspotState) -> None:
        nm.down()
        nm.remove_connection()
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


STRATEGIES: List[Strategy] = [HostapdStrategy(), NmVirtualStrategy(), P2pStrategy(), NmSingleStrategy()]
BY_NAME: Dict[str, Strategy] = {s.name: s for s in STRATEGIES}
# Names used in state/CLI by apsta <= 0.6.
BY_NAME["nmcli-force"] = BY_NAME["nmcli-single"]


def for_state(state: HotspotState) -> Strategy:
    return BY_NAME.get(state.method, BY_NAME["nmcli-single"])


def candidates(method: str) -> List[Strategy]:
    if method in ("", "auto", None):
        return list(STRATEGIES)
    if method not in BY_NAME:
        raise UsageError(f"Unknown method '{method}'. Choose from: auto, {', '.join(s.name for s in STRATEGIES)}")
    return [BY_NAME[method]]
