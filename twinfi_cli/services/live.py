"""Changing a running hotspot: blocked devices and speed limits, live and saved; device names."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Set, Tuple

from .. import state as state_store
from ..config import model, store
from ..core.errors import SetupError, TwinfiError, UsageError
from ..net import clients, forwards, hostapd, subnet
from ..net.strategies import sharing
from ..net.strategies.base import DeviceRules
from ..schema import Config, Settings
from ..state import HotspotState
from . import lifecycle


def runs_other_profile(config: Config) -> Optional[str]:
    """The running hotspot's profile when it isn't the active one, else None."""
    st = lifecycle.current()
    if st is None or st.profile is None or st.profile == model.active_name(config):
        return None
    return st.profile


def remember_block(mac: str, blocked: bool, profile: Optional[str] = None) -> bool:
    """Save ``mac`` in (or remove it from) a profile's blocklist, for later starts.

    The profile is ``profile`` if it still exists, else the active one. True if
    that changed the list. The caller holds the command lock.
    """
    config = store.load()
    changed = model.set_blocked(config, mac, blocked, profile)
    if changed:
        store.save(config)
    return changed


def remember_limit(mac: str, kbps: Optional[int], profile: Optional[str] = None) -> bool:
    """Save a speed limit (None: remove it) in a profile, as remember_block. The caller holds the command lock."""
    config = store.load()
    changed = model.set_limit(config, mac, kbps, profile)
    if changed:
        store.save(config)
    return changed


def remember_cap(mac: str, mb: Optional[int], profile: Optional[str] = None) -> bool:
    """Give a device its own data cap (0: none; None: the profile's), as remember_limit.
    The watcher reads it at its next count. The caller holds the command lock."""
    config = store.load()
    changed = model.set_cap(config, mac, mb, profile)
    if changed:
        store.save(config)
    return changed


def give_pass(mac: str, until: Optional[datetime], profile: Optional[str] = None) -> bool:
    """Let a device join until ``until``, then the watcher blocks it (None: call the pass off,
    leaving the device as it is). A guest isn't blocked meanwhile, on the air nor in the profile.
    True if that changed the profile. The caller holds the command lock."""
    allowed = model.profile_or_active(store.load(), profile)["allowed_macs"]
    if until is not None and allowed is not None and mac not in allowed:
        raise UsageError(
            f"Only the devices in allowed_macs may join, and {mac} isn't one of them.",
            hints=["Add it first: sudo twinfi config --set allowed_macs=..., with the devices already there"],
        )
    st = lifecycle.current()
    if until is not None and st is not None and mac in st.blocked:
        clients.unblock(st, mac)
        state_store.save(st)
    config = store.load()
    changed = model.set_pass(config, mac, until, profile)
    if until is not None:
        changed = model.set_blocked(config, mac, False, profile) or changed
    if changed:
        store.save(config)
    return changed


def remember_name(mac: str, name: Optional[str]) -> bool:
    """Name a device (None: forget its name) for every profile; True if that changed it.
    The caller holds the command lock."""
    config = store.load()
    changed = model.set_device_name(config, mac, name)
    if changed:
        store.save(config)
    return changed


def apply_limits(limits: Optional[Dict[str, int]]) -> Optional[str]:
    """Bring the running hotspot's speed limits in line with ``limits``, the profile's new ones.

    Returns what happened, in words for the user, or None when nothing changed.
    The caller holds the command lock.
    """
    st = lifecycle.current()
    if st is None:
        return None
    wanted = dict(limits or {})
    macs = sorted(set(wanted) | set(st.client_limits) | set(st.capped))
    changed = [
        m for m in macs if clients.effective_kbps(st, m, wanted.get(m)) != clients.saved_kbps(st.client_limits, m)
    ]
    failed = []
    for mac in changed:
        try:
            clients.apply_kbps(st, mac, wanted.get(mac))
        except TwinfiError:
            failed.append(mac)
    state_store.save(st)
    if failed:
        return f"Couldn't limit {', '.join(failed)} now; that applies when the hotspot next starts."
    if changed:
        return "Applied to the running hotspot."
    return None


def remember_paused(mac: str, paused: bool, profile: Optional[str] = None) -> bool:
    """Pause a device or resume it in a profile, as remember_limit; sync_paused applies it."""
    config = store.load()
    changed = model.set_paused(config, mac, paused, profile)
    if changed:
        store.save(config)
    return changed


def remember_downtime(mac: str, when: Optional[str], profile: Optional[str] = None) -> bool:
    """Set when a device has no internet (None: it always has it), as remember_paused."""
    config = store.load()
    changed = model.set_downtime(config, mac, when, profile)
    if changed:
        store.save(config)
    return changed


def local_now() -> datetime:
    """Local time, naive, as the devices' downtime is."""
    time.tzset()  # a long-running watcher otherwise keeps the time zone it started in
    return datetime.now()


def remember_screen_time(mac: str, minutes: Optional[int], profile: Optional[str] = None) -> bool:
    """Set how long a device has internet each day (None: no limit), as remember_paused."""
    config = store.load()
    changed = model.set_screen_time(config, mac, minutes, profile)
    if changed:
        store.save(config)
    return changed


def offline_now(profile: Settings) -> Set[str]:
    """The devices without internet now, by the settings of ``profile`` (see model.offline)."""
    now = local_now()
    return model.offline(profile, now, state_store.load_screen_time(now.date()))


def screen_time_today() -> Dict[str, int]:
    """MAC -> the seconds it used the internet today, of the devices with a screen time."""
    return state_store.load_screen_time(local_now().date())


def sync_paused() -> Tuple[List[str], List[str], Dict[str, str]]:
    """Take the internet from the devices that shouldn't have it now (see offline_now, by the
    profile the hotspot runs), and give it back to the others.

    Returns the devices paused, those resumed and those that couldn't be paused, with why.
    The caller holds the command lock.
    """
    st = lifecycle.current()
    if st is None:
        return [], [], {}
    wanted = offline_now(model.profile_or_active(store.load(), st.profile))
    paused: List[str] = []
    failed: Dict[str, str] = {}
    for mac in sorted(wanted - set(st.paused)):
        try:
            clients.pause(st, mac)
            paused.append(mac)
        except TwinfiError as exc:
            failed[mac] = exc.message
    resumed = [mac for mac in st.paused if mac not in wanted]
    for mac in resumed:
        clients.resume(st, mac)
    if paused or resumed:
        state_store.save(st)
    return paused, resumed, failed


def apply_paused() -> Optional[str]:
    """sync_paused, with what happened in words for the user; None when nothing changed."""
    paused, resumed, failed = sync_paused()
    if failed:
        return " ".join(failed.values())
    return "Applied to the running hotspot." if paused or resumed else None


def apply_device_rules() -> Optional[str]:
    """Bring the running hotspot's fixed addresses, forwarded ports and blocked sites in line with its profile's.

    Returns what happened, in words for the user, or None when no hotspot runs. The caller holds
    the command lock.
    """
    st = lifecycle.current()
    if st is None:
        return None
    if st.subnet is None:
        return f"The running hotspot ({st.method}) can't: this needs hostapd or Wi-Fi Direct (method)."
    rules = DeviceRules.of(model.profile_or_active(store.load(), st.profile))
    ports = sharing.forwarded(st, rules)
    forwards.clean_up(kept=ports)  # first: a port must not stay open, or lead elsewhere, if the rest fails
    connected = clients.list_clients(st)
    if sharing.update_dnsmasq(st, rules):
        _renew(st, connected, rules.addresses)
    try:
        notes = sharing.block_sites(st, rules)
    finally:  # the ports don't depend on it
        forwards.apply(st.ap_interface, ports)
    return " ".join(["Applied to the running hotspot.", *notes])


PEOPLE_NEED_HOSTAPD = "People's own passwords don't work on this hotspot: they need hostapd (method)."


def remember_person(name: str, password: Optional[str], profile: Optional[str] = None) -> None:
    """Give ``name`` a password of their own, or (None) take it away, as remember_paused."""
    config = store.load()
    profile = profile if profile in config["profiles"] else model.active_name(config)
    if password is not None:
        join = state_store.load_join() if lifecycle.current() else None
        shared = (config["profiles"][profile]["password"], join["password"] if join else None)
        if password in (*shared, *store.load_people(profile).values()):
            raise UsageError("That password is in use already: taking it away wouldn't keep anyone out.")
        model.set_person(config, name, True, profile)
        store.save_person(config, profile, name, password)  # first: a name must not be without one
        store.save(config)
    else:
        model.set_person(config, name, False, profile)
        store.save(config)
        store.save_person(config, profile, name, None)


def people_problem() -> Optional[str]:
    """Why the running hotspot doesn't take people's own passwords, if it doesn't."""
    st = lifecycle.current()
    if st is not None and st.method != "hostapd":
        return PEOPLE_NEED_HOSTAPD
    if st is not None and not hostapd.takes_people():  # it offers WPA3, which can't tell several passwords apart
        return "Restart the hotspot to apply: sudo twinfi restart"
    return None


def apply_people() -> Optional[str]:
    """Bring the passwords the running hotspot takes in line with its profile's people. What
    happened, as apply_device_rules; those whose password is gone are disconnected."""
    st = lifecycle.current()
    if st is None:
        return None
    config, join = store.load(), state_store.load_join()
    known = store.load_people(st.profile or model.active_name(config))
    people = {
        name: known[name] for name in model.profile_or_active(config, st.profile)["people"] or [] if name in known
    }
    problem = people_problem()
    if problem is not None or join is None:
        return problem if people else None
    hostapd.write_psks(join["ssid"], join["password"], people)
    if not hostapd.reload_psks(st.ap_interface):
        raise SetupError(
            "hostapd didn't read the passwords again, so the old ones still work.",
            hints=["Restart the hotspot: sudo twinfi restart"],
        )
    note_people(st)
    return "Applied to the running hotspot."


def note_people(st: HotspotState) -> None:
    """Record whose password each connected device joined with, for `twinfi status` without root."""
    if st.method != "hostapd" or not hostapd.takes_people():
        return
    names = model.profile_or_active(store.load(), st.profile)["people"] or []
    seen = hostapd.people_connected(st.ap_interface, names) if names else {}
    if seen != state_store.load_people_seen():  # None before the first time
        state_store.save_people_seen(seen)


def _renew(st: HotspotState, connected: List[clients.Client], addresses: Mapping[str, int]) -> None:
    """Have the devices join again that have another address than their fixed one, or another's fixed one."""
    fixed = subnet.fixed(st.subnet, addresses) if st.subnet else {}
    owners = {address: mac for mac, address in fixed.items()}
    for client in connected:
        wrong = fixed.get(client.mac, client.ip) != client.ip or owners.get(client.ip, client.mac) != client.mac
        if client.ip and wrong:
            try:
                clients.disconnect(st, client.mac, block=False)
            except TwinfiError:
                pass  # it gets the address when its lease is renewed, within hours


def remember_address(mac: str, number: Optional[int], profile: Optional[str] = None) -> bool:
    """Set a device's fixed address (None: any), as remember_paused."""
    config = store.load()
    changed = model.set_address(config, mac, number, profile)
    if changed:
        store.save(config)
    return changed


def remember_site(site: str, blocked: bool, mac: Optional[str] = None, profile: Optional[str] = None) -> bool:
    """Block a site for everyone, or for ``mac``, or stop that, as remember_paused."""
    config = store.load()
    changed = model.set_site_blocked(config, site, blocked, mac, profile)
    if changed:
        store.save(config)
    return changed


def remember_block_ads(on: bool, profile: Optional[str] = None) -> bool:
    """Block ads or not, as remember_paused."""
    config = store.load()
    changed = model.set_block_ads(config, on, profile)
    if changed:
        store.save(config)
    return changed


def remember_forward(outside: str, inside: Optional[str], profile: Optional[str] = None) -> bool:
    """Lead a port to a device (None: to none any more), as remember_paused."""
    config = store.load()
    changed = model.set_forward(config, outside, inside, profile)
    if changed:
        store.save(config)
    return changed


def apply_data_cap(over: Set[str]) -> Tuple[List[str], List[str]]:
    """Slow the devices in ``over`` (past the data_cap) to CAPPED_KBPS, and give those no longer
    over it (the cap was raised or turned off) their own limits back.

    Returns the devices slowed and those let go. A device that can't be slowed now
    is left out, to be tried again. The caller holds the command lock.
    """
    st = lifecycle.current()
    if st is None:
        return [], []
    own = model.profile_or_active(store.load(), st.profile)["client_limits"] or {}
    slowed = [mac for mac in sorted(over) if mac not in st.capped]
    released = [mac for mac in st.capped if mac not in over]
    for mac in released:
        st.capped.remove(mac)
        try:
            clients.apply_kbps(st, mac, own.get(mac))
        except TwinfiError:
            clients.clear_limit(st, mac)  # its own limit can't be had now: none beats the cap's
    for mac in list(slowed):
        st.capped.append(mac)
        try:
            clients.apply_kbps(st, mac, own.get(mac))
        except TwinfiError:
            st.capped.remove(mac)
            slowed.remove(mac)
    state_store.save(st)
    return slowed, released


def apply_blocklist(blocked: Optional[List[str]]) -> Optional[str]:
    """Bring the running hotspot's blocks in line with ``blocked``, the profile's new list.

    Returns what happened, in words for the user, or None when no hotspot runs.
    The caller holds the command lock.
    """
    st = lifecycle.current()
    if st is None:
        return None
    wanted = list(blocked or [])
    added = [mac for mac in wanted if mac not in st.blocked]
    removed = [mac for mac in st.blocked if mac not in wanted]
    failed = []
    for mac in added:
        try:
            clients.disconnect(st, mac, block=True)
        except TwinfiError:
            failed.append(mac)
    for mac in removed:
        clients.unblock(st, mac)
    state_store.save(st)
    if failed:
        return f"Couldn't block {', '.join(failed)} now; that applies when the hotspot next starts."
    if added or removed:
        return "Applied to the running hotspot."
    return None


def with_running_state(action: str) -> HotspotState:
    """Load the live state for a client-management action (root, locked)."""
    lifecycle.require_root(action)
    st = lifecycle.current()
    if st is None:
        raise TwinfiError("The hotspot is not running.", hints=["Start it: sudo twinfi start"])
    return st
