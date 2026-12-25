"""Changing a running hotspot: blocked devices and speed limits, live and saved; device names."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .. import state as state_store
from ..config import groups, model, store
from ..core import paths
from ..core.errors import SetupError, TwinfiError, UsageError
from ..net import clients, forwards, hostapd, nm, subnet
from ..net.strategies import hostapd_ap, sharing
from ..net.strategies.base import DeviceRules
from ..schema import Config, DeviceGroup, Join, Settings
from ..state import HotspotState
from . import guest, lifecycle

logger = logging.getLogger(__name__)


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


def remember_group(name: str, change: groups.Change, profile: Optional[str] = None) -> str:
    """Change a group of devices, as remember_paused; its name as saved. apply_groups applies it."""
    config = store.load()
    name = model.change_group(config, name, change, profile)
    store.save(config)
    return name


def remember_group_devices(name: str, macs: Sequence[str], profile: Optional[str] = None) -> Dict[str, str]:
    """Put devices in a group, made if there is none, as remember_group; the groups they were in."""
    config = store.load()
    moved = model.add_to_group(config, name, macs, profile)
    store.save(config)
    return moved


def forget_group(name: str, macs: Sequence[str], profile: Optional[str] = None) -> Tuple[str, List[str]]:
    """Take devices out of a group, or without any delete it, as remember_group; its name, and those
    of the devices that weren't in it."""
    config = store.load()
    absent: List[str] = []

    def change(group: DeviceGroup) -> None:
        absent.extend(mac for mac in macs if mac not in group["devices"])
        group["devices"] = [mac for mac in group["devices"] if mac not in macs]

    name = model.change_group(config, name, change, profile)
    if not macs:
        model.remove_group(config, name, profile)
    store.save(config)
    return name, absent


def groups_block_sites(profile: Optional[str] = None) -> bool:
    """Is a site blocked for a group, so that who is in it matters to the hotspot's DNS?"""
    found = model.profile_or_active(store.load(), profile)["device_groups"] or {}
    return any(group["blocked_sites"] for group in found.values())


def apply_groups(sites: bool) -> List[str]:
    """Bring the running hotspot in line with the groups; what happened, in words for the user.
    ``sites``: what is blocked for whom may have changed too."""
    st = lifecycle.current()
    if st is None:
        return []
    paused, rules = apply_paused(), None
    if not sites:
        return [paused] if paused else []
    if st.subnet is not None or DeviceRules.of(model.profile_or_active(store.load(), st.profile)).client_sites:
        rules = apply_device_rules()
    return [message for message in (paused, rules if rules != paused else None) if message]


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
    if st is None or lifecycle.settings_lost(st):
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
        sharing.renote(st, notes)
    finally:  # neither the ports nor the guest network depend on it
        try:
            forwards.apply(st.ap_interface, ports)
        finally:
            guest_notes = guest.follow_guest(st)
            state_store.save(st)
    notes += guest_notes
    return " ".join(["Applied to the running hotspot.", *notes])


METERED_NOTE = "Android devices are told this connection is metered, so they save data."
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
        if guest.guest_has_password(config, password, profile):
            raise UsageError("The guest network has that password: its guests could join yours. Choose another.")
        model.set_person(config, name, True, profile)
        store.save_person(config, profile, name, password)  # first: a name must not be without one
        store.save(config)
    else:
        model.set_person(config, name, False, profile)
        store.save(config)
        store.save_person(config, profile, name, None)


def _own_passwords(st: HotspotState, config: Config) -> Dict[str, str]:
    """Name -> password, of the people of the profile ``st`` runs."""
    known = store.load_people(st.profile or model.active_name(config))
    return {n: known[n] for n in model.profile_or_active(config, st.profile)["people"] or [] if n in known}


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
    st, join = lifecycle.current(), state_store.load_join()
    if st is None or join is None:
        return None
    people = _own_passwords(st, store.load())
    if st.method != "hostapd":
        return PEOPLE_NEED_HOSTAPD if people else None
    if not hostapd.takes_people():
        if not people:
            return None
        try:
            _change_network(st, join, st.allowed_macs, wpa3=False, people=people)
        except SetupError:
            return people_problem()
        return "The hotspot uses WPA2 only now, so the devices joined again."
    hostapd.write_psks(join["ssid"], join["password"], people)
    if not hostapd.reload_psks(st.ap_interface):
        raise SetupError(
            "hostapd didn't read the passwords again, so the old ones still work.",
            hints=["Restart the hotspot: sudo twinfi restart"],
        )
    note_people(st)
    return "Applied to the running hotspot."


def _change_network(st: HotspotState, join: Join, allowed: List[str], wpa3: bool, people: Mapping[str, str]) -> bool:
    """Have the running hostapd offer this network in place of its own, on the same channel; True if that
    changed anything. SetupError if it can't: it then offers the old one again."""
    before = state_store.load_join() or join
    old = paths.HOSTAPD_CONF.read_text(encoding="utf-8")
    wanted = hostapd_ap.network(join["ssid"], join["password"], join["hidden"], bool(allowed), wpa3)
    new = hostapd.with_network(old, wanted)
    changed = new != old or allowed != st.allowed_macs
    if changed:
        hostapd.write_acl_files(allowed, st.blocked)
        hostapd.write_psks(join["ssid"], join["password"], people)
    if changed and not hostapd_ap.reload(st, new):
        hostapd.write_acl_files(st.allowed_macs, st.blocked)
        hostapd.write_psks(before["ssid"], before["password"], people)
        hostapd_ap.reload(st, old)
        raise SetupError("hostapd didn't take the new settings while running.")
    st.ssid, st.security, st.allowed_macs = join["ssid"], "wpa2/wpa3" if wpa3 else "wpa2", list(allowed)
    if changed:
        st.notes = [note for note in st.notes if not note.startswith("Security: ")]
        state_store.save(st)
        state_store.save_join(join["ssid"], join["password"], join["hidden"])
        note_people(st)
    return changed


# Settings that :func:`apply_network` can apply to a running hotspot; WPA3 only taken away, not added.
NETWORK_KEYS = frozenset(("ssid", "password", "security", "hidden", "allowed_macs", "metered"))


def apply_network(keys: Collection[str]) -> Optional[str]:
    """Apply the active profile's ``keys`` (of NETWORK_KEYS) to the running hotspot, which runs that
    profile. What happened, in words for the user; None if it needs a restart instead (or none runs).
    The caller holds the command lock."""
    st, config, running = lifecycle.current(), store.load(), state_store.load_join()
    if st is None or running is None or not config["password"]:
        return None
    applied, metered = "Applied to the running hotspot.", nm.announce_metered(config["metered"])
    if not set(keys) - {"metered"}:
        return applied if set_metered(st, metered) and _follow_guest(st) else None
    if st.method != "hostapd":
        return None
    people = _own_passwords(st, config)
    wpa3 = config["security"] == "auto" and hostapd.can_offer_wpa3(config["password"]) and not people
    could = hostapd.can_offer_wpa3(running["password"]) and "security" not in keys
    if wpa3 and st.security != "wpa2/wpa3" and not could:
        return None  # it may offer WPA3 now, if this card can: only a start finds that out
    join: Join = {"ssid": config["ssid"], "password": config["password"], "hidden": config["hidden"]}
    wpa3 = wpa3 and st.security == "wpa2/wpa3"
    try:
        if "metered" in keys and not set_metered(st, metered):
            return None  # before the network, which would have changed without a word
        changed = _change_network(st, join, config["allowed_macs"] or [], wpa3, people)
    except SetupError as exc:
        logger.warning("%s", exc.message)
        return None
    _follow_guest(st)
    if changed and (join["ssid"], join["password"]) != (running["ssid"], running["password"]):
        applied = f"{applied} Devices need the new name or password to join it."
    elif changed:
        applied = f"{applied} The devices join again by themselves."
    return applied


def _follow_guest(st: HotspotState) -> bool:
    """The guest network, after a change of the hotspot's own."""
    guest.follow_guest(st)
    state_store.save(st)
    return True


def set_metered(st: HotspotState, metered: bool) -> bool:
    """Tell the devices of the running hotspot whether it's metered: they join again to learn it.
    False if only a restart can. The caller holds the command lock."""
    if st.metered == metered:
        return True
    if st.subnet is None:
        return False  # NetworkManager's own DHCP server
    rules = DeviceRules.of(model.profile_or_active(store.load(), st.profile))
    before, st.metered = st.metered, metered
    try:
        sharing.update_dnsmasq(st, rules)
    except SetupError as exc:
        logger.warning("%s", exc.message)
        st.metered = before
        sharing.update_dnsmasq(st, rules)  # as it was: without dnsmasq, devices have no DNS
        return False
    st.notes = [note for note in st.notes if note != METERED_NOTE] + ([METERED_NOTE] if metered else [])
    guest.follow_guest(st)  # before guests join again
    state_store.save(st)
    for client in clients.list_clients(st):
        try:
            clients.disconnect(st, client.mac, block=False)
        except TwinfiError:
            pass  # it learns it when it next joins
    return True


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
        if client.ip and wrong and not client.guest:  # guests have none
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
