"""hostapd + dnsmasq on a virtual interface: the preferred method, with client management."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from typing import Optional

from ...core import fsutil, output, paths, selinux, shell
from ...core.errors import SetupError
from ...state import HotspotState
from .. import hostapd, iface, networkd, nm, radio, supervisor
from ..radio import RadioMode
from ..transaction import Transaction
from . import guest
from .base import StartContext, Strategy
from .sharing import hostapd_daemon, share_connection, unshare_connection


def _remove_acl_files() -> None:
    for path in (paths.HOSTAPD_ACCEPT, paths.HOSTAPD_DENY, paths.HOSTAPD_PSKS):
        fsutil.remove(path)


def _security_note(ctx: StartContext, offered_wpa3: bool, wpa3: bool) -> Optional[str]:
    if wpa3:
        return "Security: WPA2 and WPA3; each device uses the best one it supports."
    if offered_wpa3:
        return (
            "Security: WPA2 only. hostapd didn't start with WPA3 offered on this card; "
            "set security to wpa2 to skip that attempt."
        )
    if ctx.people:
        return "Security: WPA2 only, so that people can have passwords of their own."
    if ctx.security == "auto":
        return "Security: WPA2 only. WPA3 needs a password; a 64-digit hex key works with WPA2 only."
    return None


def network(ssid: str, password: str, hidden: bool, allowlist: bool, wpa3: bool) -> hostapd.Network:
    """The network hostapd offers, with its lists and keys in twinfi's files."""
    return hostapd.Network(
        ssid,
        password,
        hidden,
        accept_file=str(paths.HOSTAPD_ACCEPT) if allowlist else None,
        deny_file=str(paths.HOSTAPD_DENY),
        wpa3=wpa3,
        psk_file=None if wpa3 else str(paths.HOSTAPD_PSKS),
    )


def reload(state: HotspotState, conf: str) -> bool:
    """Have the running hostapd take ``conf``, with the same radio options, and the lists and keys in
    their files; False if it didn't. The devices are disconnected, and join again if they still may."""
    sup, daemon = supervisor.get(state.supervisor), hostapd_daemon()
    fsutil.atomic_write(paths.HOSTAPD_CONF, conf, mode=0o600, label=selinux.HOSTAPD)
    # hostapd keeps its old settings without a word if it can't take the new ones. So its deny list
    # gets a random address too, which it knows only once it has read the files.
    denied, marker = paths.HOSTAPD_DENY.read_text(encoding="utf-8"), "02:" + os.urandom(5).hex(":")
    fsutil.atomic_write(paths.HOSTAPD_DENY, f"{denied}{marker}\n", mode=0o600, label=selinux.HOSTAPD)
    try:
        return (
            sup.reload(daemon)
            and hostapd.wait_denied(state.ap_interface, marker)
            and hostapd.wait_enabled(state.ap_interface, timeout=5, alive=lambda: sup.running(daemon))
        )
    finally:
        fsutil.atomic_write(paths.HOSTAPD_DENY, denied, mode=0o600, label=selinux.HOSTAPD)


def _keep_others_away(ap: str, tx: Transaction) -> None:
    """From ``ap``, which doesn't exist yet: what configures this computer's network leaves it alone."""
    nm.keep_away(ap)
    tx.on_rollback("let NetworkManager manage the interface again", nm.release)
    networkd.keep_away(ap)
    tx.on_rollback("let systemd-networkd manage the interface again", networkd.release)


def _left_interface() -> Optional[str]:
    """The interface a killed hostapd start created, if twinfi's own files name it.

    hostapd.conf names it; a start killed before writing that has already kept
    it from NetworkManager (``nm.keep_away`` runs before the interface exists).
    """
    for path, pattern in (
        (paths.HOSTAPD_CONF, r"^interface=(\S+)$"),
        (nm.unmanaged_conf_path(), r"interface-name:([^\s;]+)"),
    ):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")  # a damaged file mustn't stop a stop
        except OSError:
            continue
        match = re.search(pattern, text, re.MULTILINE)
        if match:
            return match.group(1)
    return None


def clean_up() -> None:
    """Undo what a hostapd start that was killed before it saved its state left behind.

    Only what twinfi's own files name: the hostapd its unit or pidfile runs and
    the interface it created. The interface goes before NetworkManager is let
    back, or NetworkManager would adopt it. Never fails.
    """
    guest.clean_up()
    ap = _left_interface()
    supervisor.stop_left_behind(hostapd_daemon())
    if ap and iface.exists(ap):
        iface.delete(ap)
    _remove_acl_files()
    fsutil.remove(paths.HOSTAPD_CONF)
    nm.release()
    networkd.release()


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

        _keep_others_away(iface.ap_name(ctx.base.name), tx)
        ctx.keep_to_vpn(iface.ap_name(ctx.base.name))
        ap, _mac = iface.create_virtual_ap(ctx.base.name)
        tx.on_rollback(f"delete {ap}", lambda: iface.delete(ap))
        nm.set_managed(ap, False)

        # The deny file exists even when empty, so devices blocked while the hotspot
        # runs stay blocked if systemd restarts a crashed hostapd.
        hostapd.write_acl_files(ctx.allowed_macs, ctx.blocked)
        hostapd.write_psks(ctx.ssid, ctx.password, ctx.people)
        tx.on_rollback("remove the MAC lists", _remove_acl_files)
        # WPA3 can't find out whose password a device uses, so with several it's WPA2 for all.
        wpa3 = ctx.security == "auto" and hostapd.can_offer_wpa3(ctx.password) and not ctx.people
        cfg = hostapd.HostapdConfig(
            ap,
            ctx.channel,
            ctx.country,
            str(paths.HOSTAPD_CTRL_DIR),
            network(ctx.ssid, ctx.password, ctx.hidden, bool(ctx.allowed_macs), wpa3),
            isolate=ctx.isolate,
        )
        hostapd_d = hostapd_daemon()
        tx.on_rollback("remove hostapd.conf", lambda: fsutil.remove(paths.HOSTAPD_CONF))
        tx.on_rollback("stop hostapd", lambda: sup.stop(hostapd_d))

        def run_hostapd(mode: RadioMode) -> None:
            fsutil.atomic_write(
                paths.HOSTAPD_CONF, hostapd.render(replace(cfg, mode=mode)), mode=0o600, label=selinux.HOSTAPD
            )
            sup.start(hostapd_d)  # replaces the one from a previous attempt
            if mode == radio.BASIC and cfg.network.wpa3 and sup.kind == "systemd":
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
                    f"hostapd did not start broadcasting on {ap}.{selinux.explain(logs)}",
                    hints=logs.splitlines()[-4:] if logs else ["Run with TWINFI_DEBUG=1 for details."],
                )
            # On a 40 MHz or wider channel hostapd may swap its halves to match a
            # neighbour, which would take the hotspot off the WiFi's channel.
            if mode.width > 20 and hostapd.current_channel(ap) not in (None, ctx.channel.number):
                raise SetupError("hostapd moved the hotspot to another channel.")

        modes = ctx.radio_modes(self.name)
        offered_wpa3 = wpa3
        try:
            mode, _ = radio.first_working(modes, run_hostapd, ctx.fast_until)
        except SetupError as exc:
            # A hostapd that can't do WPA3 exits at once. One still running never
            # came up for another reason (e.g. NetworkManager holds the interface),
            # and a WPA2 attempt would only delay the next method.
            if not wpa3 or sup.running(hostapd_d):
                raise
            # Some cards, drivers or hostapd builds can't do WPA3 (SAE) as an access
            # point. Rather than no hotspot, one with WPA2 only, the most compatible way.
            output.dbg("hostapd failed with WPA3 offered; trying WPA2 only", reason=exc.message)
            wpa3 = False
            cfg.network = network(ctx.ssid, ctx.password, ctx.hidden, bool(ctx.allowed_macs), wpa3)
            mode = modes[-1]
            run_hostapd(mode)
        state = self._base_state(ctx, ap, mode, wifi6=mode.ax)
        state.security = "wpa2/wpa3" if wpa3 else "wpa2"
        note = _security_note(ctx, offered_wpa3, wpa3)
        if note:
            state.notes.append(note)
        share_connection(
            ap,
            tx,
            state,
            metered=ctx.metered,
            isolate=ctx.isolate,
            ipv6=ctx.ipv6,
            rules=ctx.rules,
        )
        state.allowed_macs = list(ctx.allowed_macs)
        state.blocked = list(ctx.blocked)
        return state

    def stop(self, state: HotspotState) -> None:
        guest.clean_up()
        unshare_connection(state)
        supervisor.get(state.supervisor).stop(hostapd_daemon())
        if iface.exists(state.ap_interface):
            iface.delete(state.ap_interface)
        fsutil.remove(paths.HOSTAPD_CONF)
        _remove_acl_files()
        nm.release()
        networkd.release()

    def daemons_running(self, state: HotspotState) -> bool:
        return supervisor.get(state.supervisor).running(hostapd_daemon())
