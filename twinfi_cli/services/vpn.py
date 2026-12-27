"""The devices that go through a VPN of this computer: choosing them, and keeping the running hotspot in line."""

from __future__ import annotations

import logging
import os
from typing import List, Optional, Sequence

from .. import state as state_store
from ..config import model, store
from ..core.errors import SettingsLost, SetupError, UsageError
from ..net import sitefilter, vpnlink, vpnwall
from ..net.strategies import sharing
from ..net.strategies.base import DeviceRules, VpnChoice
from ..schema import Config, Settings, TunnelJson, VpnJson, VpnRecord
from ..state import HotspotState
from . import guest, lifecycle, vpnfiles

# What the VPN does for the devices (VpnJson.state).
ON, DOWN, NOT_APPLIED, WAITING = "on", "down", "not_applied", "waiting"
APPLY = "Apply it: sudo twinfi vpn on"

logger = logging.getLogger(__name__)


class PastTheVpn(SetupError):
    """Devices that should go through the VPN can't be kept to it."""


class SitesNotBlocked(SetupError):
    """The VPN is off, but the DNS that blocks sites couldn't be put back in its place."""


def choose_vpn(setting: Optional[str], devices: Optional[Sequence[str]], profile: Optional[str]) -> Optional[str]:
    """Send ``devices`` (None: all) through the VPN ``setting`` (None: none of them), in ``profile`` (None: the
    active one) and on the running hotspot. What happened there, as apply_vpn. SetupError, with the settings as
    they were, if the running hotspot can't; SitesNotBlocked if only the VPN is off.
    The caller holds the command lock."""
    if setting is not None and setting != vpnlink.AUTO:
        require_vpn(setting)
    config = store.load()
    before = model.profile_or_active(model.normalize(config), profile)
    if model.set_vpn(config, setting, devices, profile):
        store.save(config)
    return apply_saved_vpn(before, profile)


def apply_saved_vpn(before: Settings, profile: Optional[str]) -> Optional[str]:
    """:func:`apply_vpn` for settings just saved in ``profile``. If devices can't be kept to that VPN, the one
    in ``before`` is put back, and it raises PastTheVpn."""
    try:
        return apply_vpn()
    except PastTheVpn:
        config = store.load()
        model.set_vpn(config, before["vpn"], before["vpn_devices"], profile)
        store.save(config)
        apply_vpn()
        raise


def require_vpn(name: str) -> None:
    """UsageError if ``name`` is an interface, but no VPN's: devices would go out by it unprotected."""
    refusal = vpnlink.refusal(name)
    tunnels = [tunnel.name for tunnel in vpnlink.tunnels()]
    if state_store.interface_exists(name) and name not in tunnels:
        known = ", ".join(tunnels)
        hint = f"This computer's: {known}" if known else "None is up: connect the VPN first, or use auto."
        raise UsageError(refusal or f"{name} isn't a VPN.", hints=[hint])


def apply_vpn() -> Optional[str]:
    """Bring the running hotspot in line with its profile's VPN; what is in the way, or "" for nothing, or
    None if no hotspot runs. PastTheVpn if devices can't be kept to it, SitesNotBlocked if it is off and the
    blocked sites aren't back: the watcher tries again. SettingsLost, with nothing changed, if the settings are.
    The caller holds the command lock."""
    st = lifecycle.current()
    if st is None:
        if not store.lost() and VpnChoice.of(model.profile_or_active(store.load(), None)) is None:
            vpnwall.forget()
        return None
    if lifecycle.settings_lost(st):
        raise SettingsLost()
    config = store.load()
    settings = model.profile_or_active(config, st.profile)
    choice = VpnChoice.of(settings)
    if choice is None:
        vpnwall.clean_up()
        vpnwall.forget()
    else:
        try:
            vpnwall.close(st.ap_interface, choice.setting, choice.devices)
        except SetupError as exc:
            raise PastTheVpn(exc.message, hints=exc.hints) from exc
    unblocked: Optional[SitesNotBlocked] = None
    try:
        notes = _send_names(st, choice is not None, DeviceRules.of(settings))
    except SitesNotBlocked as exc:
        unblocked, notes = exc, [f"{sharing.VPN_NOTE}{exc.message}"]
    sharing.renote(st, notes)
    guest.follow_guest(st, config)
    state_store.save(st)
    if unblocked is not None:
        raise unblocked
    problems = [note for note in notes if note.startswith(sharing.VPN_NOTE)]
    return " ".join(note[len(sharing.VPN_NOTE) :] for note in problems)


def _send_names(st: HotspotState, by_vpn: bool, rules: DeviceRules) -> List[str]:
    """Let the devices into the VPN, and their DNS with them; the notes about it. SitesNotBlocked if they
    don't go through one, and their DNS can't be sent where it was."""
    if st.subnet is None:  # NetworkManager's: nothing but the VPN needs DNS of twinfi's
        rules = DeviceRules()
    try:
        return sharing.block_sites(st, rules)
    except SetupError as exc:
        if not by_vpn:
            raise SitesNotBlocked(
                f"Devices don't go through the VPN any more, but they may reach blocked sites, or get no DNS: "
                f"{exc.message}",
                hints=["twinfi tries again while it watches the hotspot. Or restart it: sudo twinfi restart"],
            ) from exc
        return [f"{sharing.VPN_NOTE}{exc.message} Devices may get no DNS."]


def vpn_is_well(st: HotspotState, look_closer: bool = False) -> bool:
    """Do the devices of ``st`` go where its profile says, through the VPN that is up? ``look_closer``:
    ask for its DNS servers too, and look whether the hint about them still holds."""
    choice, record = VpnChoice.of(model.profile_or_active(store.load(), st.profile)), vpnwall.remembered()
    if choice is None or record is None:
        left = any(note.startswith(sharing.VPN_NOTE) for note in st.notes)  # SitesNotBlocked
        return choice is None and record is None and not left
    return (
        _is_for(record, choice)
        and vpnwall.well(st.supervisor)
        and sitefilter.stands(st.supervisor, vpnwall.dns())
        and not (look_closer and (vpnwall.dns_changed() or not sharing.caveats_hold(st)))
    )


def _is_for(record: VpnRecord, choice: VpnChoice) -> bool:
    return (record["setting"], record["macs"]) == (choice.setting, choice.devices)


def mend_vpn() -> Optional[VpnJson]:
    """Put right what :func:`vpn_is_well` found, and how it is now. PastTheVpn if the devices aren't kept to
    the VPN, and can't be. The caller holds the command lock."""
    try:
        apply_vpn()
    except PastTheVpn as exc:
        if not vpnwall.stands():
            raise
        logger.warning("%s", exc.message)  # the rules from before still hold
    except SitesNotBlocked as exc:
        logger.warning("%s", exc.message)
    return vpn_info(store.load(), lifecycle.current())


def frozen_is_well(st: HotspotState, look_closer: bool = False) -> bool:
    """Are the devices of ``st``, whose settings are lost, kept to the VPN they went through, and is all of what was
    set up for them in place? ``look_closer`` as vpn_is_well."""
    return (
        vpnwall.well(st.supervisor, frozen=True) and _rest_is_well(st) and not (look_closer and vpnwall.dns_changed())
    )


def _rest_is_well(st: HotspotState) -> bool:
    return sitefilter.stands(st.supervisor, vpnwall.dns()) and guest.guest_is_well(st)


def follow_vpn_frozen(st: HotspotState) -> Optional[str]:
    """Follow that VPN for ``st`` by what is remembered, and close the wall if something else is in need of repair,
    which takes the settings. Why devices have no internet, or not all of it. SetupError if the hotspot can't go
    on: they can't be kept to the VPN, or it is others, outside the wall, who go without what is in need of repair.
    The caller holds the command lock."""
    trouble = None if _rest_is_well(st) else "The devices' DNS or the guest network isn't as it was set up."
    record = vpnwall.remembered()
    if trouble is not None and record is not None and record["macs"] is not None:
        raise SetupError(trouble)
    return vpnwall.follow(st.supervisor, trouble)


def follow_restored() -> List[str]:
    """Bring the running hotspot in line with settings that were restored; what that did to its devices, if
    it did. The caller holds the command lock."""
    st, had = lifecycle.current(), vpnwall.remembered() is not None
    if st is None:
        return []
    wanted = model.profile_or_active(store.load(), st.profile)["vpn"] is not None
    if not had and not wanted:
        return []
    past = "Devices use this computer's own connection now, past the VPN: "
    told = [] if wanted else [f"{past}these settings have none."]
    try:
        problem = apply_vpn()
    except PastTheVpn as exc:
        kept = "Only the devices from before are kept to the VPN: "
        return [f"{kept if vpnwall.stands() else past}{exc.message}"]
    except SitesNotBlocked as exc:
        problem = exc.message
    return [*told, problem] if problem else told


def vpn_info(config: Config, live: Optional[HotspotState]) -> Optional[VpnJson]:
    """``status.vpn``: which devices of the running hotspot, or of the active profile's, go through which VPN."""
    record = vpnwall.remembered() if live is not None else None
    lost = record is not None and lifecycle.settings_lost(live)
    if record is not None and lost:
        choice: Optional[VpnChoice] = VpnChoice(record["setting"], record["macs"])
    else:
        choice = VpnChoice.of(model.profile_or_active(config, live.profile if live is not None else None))
    if choice is None:
        return None
    info: VpnJson = {
        "setting": choice.setting,
        "devices": list(choice.devices) if choice.devices is not None else None,
        "state": WAITING,
        "interface": None,
        "dns": [],
        "problem": None,
        "hint": None,
    }
    if live is None:
        info["problem"] = vpnlink.find(choice.setting)[1]
        return info
    # Only root can look into the firewall; for others the watcher does, and puts it right.
    if record is None or not _is_for(record, choice) or (os.geteuid() == 0 and not vpnwall.stands()):
        info["state"] = NOT_APPLIED
        info["problem"] = "The VPN isn't applied: devices may use this computer's own connection. " + APPLY
    else:
        _show(info, record, live, lost)
    if lost:
        exc = SettingsLost()
        why = [info["problem"]] if info["problem"] is not None else []
        info["problem"] = " ".join([*why, exc.message, *(f"{hint}." for hint in exc.hints)])
    return info


def _show(info: VpnJson, record: VpnRecord, live: HotspotState, frozen: bool) -> None:
    """Fill in how the devices are kept to the VPN, as ``record`` has it."""
    tunnel, missing = vpnwall.look_for(record, frozen)
    info["state"] = DOWN
    if tunnel is None or tunnel.name != record["interface"]:
        failed = record["problem"] if record["interface"] is None else None
        info["problem"] = missing or failed or "Another VPN is up now: devices are sent there in a moment."
    elif not vpnwall.answers(record, live.supervisor):
        info["problem"] = record["problem"] or vpnwall.NO_DNS
    elif frozen and not record["settled"]:  # the way out couldn't be closed, though it should be
        info["problem"] = record["problem"]
    else:
        info["state"], info["interface"], info["dns"] = ON, record["interface"], record["dns"]
        info["problem"] = record["problem"] or (None if record["settled"] else "Devices may get no DNS yet.")
        info["hint"] = next((note for note in live.notes if note.startswith(sitefilter.CAVEAT)), None)


def available_vpns() -> List[TunnelJson]:
    """This computer's VPNs, and those made from a file that aren't up."""
    ours = {vpn.name: vpn for vpn in vpnfiles.imported()}
    found: List[TunnelJson] = []
    for tunnel in vpnlink.tunnels():
        made = ours.pop(tunnel.name, None)
        wanted = made is not None and made.wanted
        found.append(
            {
                "name": tunnel.name,
                "kind": tunnel.kind,
                "up": tunnel.up,
                "imported": made is not None,
                "wanted": wanted,
                "connecting": made is not None and not tunnel.up and vpnfiles.is_connecting(made),
            }
        )
    for vpn in ours.values():
        connecting = vpnfiles.is_connecting(vpn)
        found.append(
            {
                "name": vpn.name,
                "kind": vpn.kind,
                "up": False,
                "imported": True,
                "wanted": vpn.wanted,
                "connecting": connecting,
            }
        )
    return found


def vpn_through() -> Optional[str]:
    """The VPN that devices of the running hotspot go through now; None if it isn't up, or none do."""
    return vpnwall.through()
