"""groups: limits for several devices at once."""

from __future__ import annotations

import copy
from typing import List, Optional

from .. import units
from ..config import groups, model, sites, store, validate, window
from ..core import lock, output
from ..core.errors import SetupError, UsageError
from ..schema import DeviceGroup
from ..services import hotspot
from . import config as config_cmd
from .args import Args, required
from .clients import mac_of


def cmd_groups(args: Args) -> int:
    action = args.action or "list"
    if action == "list":
        return _list()
    name, devices = required(args.name, "the group's name"), args.devices or []
    if action == "add":
        return _add(name, devices)
    if action == "remove":
        return _remove(name, devices)
    if action in ("pause", "resume"):
        return _pause(name, action == "pause")
    if action == "downtime":
        return _downtime(name, required(args.window, "the times, such as 21:00-07:00 (or off)"), args.days)
    if action == "screentime":
        return _screen_time(name, required(args.length, "how long a day, such as 2h (or off)"))
    return _sites(name, args.sites or [], action == "block")


def _list() -> int:
    running = hotspot.current()
    config = store.load()
    found = model.profile_or_active(config, running.profile if running else None)["device_groups"] or {}
    for name, group in found.items():
        output.head(name)
        members = [config["device_names"].get(mac, mac) for mac in group["devices"]]
        output.detail(f"Devices       {', '.join(members) or 'none yet'}")
        for line in _limits(group):
            output.detail(line)
    if found:
        output.blank()
    else:
        output.info("There are no groups. Make one: sudo twinfi groups add Kids DEVICE…")
    return 0


def _limits(group: DeviceGroup) -> List[str]:
    return [
        *(["Paused        no internet until resumed"] if group["paused"] else []),
        *([f"Downtime      no internet {group['downtime']}"] if group["downtime"] else []),
        *([f"Screen time   {_a_day(group['screen_time'])}"] if group["screen_time"] else []),
        *([f"Blocked       {', '.join(map(sites.title, group['blocked_sites']))}"] if group["blocked_sites"] else []),
    ]


def _a_day(minutes: int) -> str:
    return f"{units.duration(minutes * 60)} a day for each device"


def _pause(name: str, paused: bool) -> int:
    def change(group: DeviceGroup) -> None:
        group["paused"] = paused

    if not paused:
        return _change(name, change, "isn't paused any more")
    hotspot.require_root("Changing groups")
    with lock.command_lock("groups"):
        running = hotspot.current()
        profile = running.profile if running else None
        before = copy.deepcopy(_saved(name, profile))
        name = hotspot.remember_group(name, change, profile)
        failed = [why for mac, why in hotspot.sync_paused()[2].items() if mac in before["devices"]]
        if failed and not before["paused"]:  # don't claim, now or at the next start, what can't be done
            hotspot.remember_group(name, lambda group: group.update(before), profile)
            hotspot.sync_paused()
    if failed:
        raise SetupError(failed[0], hints=["Needs tc flower support in the kernel (cls_flower, act_police)."])
    output.ok(f"{name} has no internet until you resume it")
    return 0


def _saved(name: str, profile: Optional[str]) -> DeviceGroup:
    found = model.profile_or_active(store.load(), profile)["device_groups"] or {}
    return found[groups.named(found, name)]


def _add(name: str, devices: List[str]) -> int:
    """Put ``devices`` in the group ``name``, made if there is none."""
    hotspot.require_root("Changing groups")
    name = validate.group(name)
    with lock.command_lock("groups"):
        macs = [mac_of(device) for device in devices]
        running = hotspot.current()
        profile = running.profile if running else None
        sites_too = hotspot.groups_block_sites(profile)
        moved = hotspot.remember_group_devices(name, macs, profile)
        applied = hotspot.apply_groups(sites=sites_too)
    output.ok(f"{len(macs)} device{'' if len(macs) == 1 else 's'} in {name}" if macs else f"Made the group {name}")
    for mac, before in moved.items():
        output.info(f"{mac} was in {before}, and isn't any more.")
    _report(applied)
    return 0


def _remove(name: str, devices: List[str]) -> int:
    """Take ``devices`` out of the group ``name``; without any, delete the group."""
    hotspot.require_root("Changing groups")
    with lock.command_lock("groups"):
        macs = [mac_of(device) for device in devices]
        running = hotspot.current()
        profile = running.profile if running else None
        sites_too = hotspot.groups_block_sites(profile)
        name, absent = hotspot.forget_group(name, macs, profile)
        applied = hotspot.apply_groups(sites=sites_too)
    for mac in macs:
        if mac in absent:
            output.info(f"{mac} wasn't in {name}.")
        else:
            output.ok(f"{mac} isn't in {name} any more")
    if not macs:
        output.ok(f"Deleted the group {name}: its limits don't hold any more")
    _report(applied)
    return 0


def _change(name: str, change: groups.Change, text: str, watched: Optional[str] = None, sites_too: bool = False) -> int:
    hotspot.require_root("Changing groups")
    with lock.command_lock("groups"):
        running = hotspot.current()
        name = hotspot.remember_group(name, change, running.profile if running else None)
        applied = hotspot.apply_groups(sites=sites_too)
    output.ok(f"{name} {text}")
    _report(applied)
    config_cmd.warn_unwatched([watched] if watched else [])
    return 0


def _report(applied: List[str]) -> None:
    for message in applied:
        output.info(message)


def _downtime(name: str, times: str, days: Optional[str]) -> int:
    when = None if times.strip().lower() == "off" else str(window.parse(times, days))
    text = f"has no internet {when}" if when else "has no downtime any more"

    def change(group: DeviceGroup) -> None:
        group["downtime"] = when

    return _change(name, change, text, "downtime" if when else None)


def _screen_time(name: str, length: str) -> int:
    minutes = None if length.strip().lower() == "off" else validate.screen_time(length)
    text = f"has {_a_day(minutes)}" if minutes else "has no screen time any more"

    def change(group: DeviceGroup) -> None:
        group["screen_time"] = minutes

    return _change(name, change, text, "screen time" if minutes else None)


def _sites(name: str, said: List[str], block: bool) -> int:
    everything = not block and said == ["all"]
    chosen = [] if everything else [sites.site(each) for each in said]
    if not chosen and not everything:
        raise UsageError("Name a site, such as example.com or tiktok.")

    def change(group: DeviceGroup) -> None:
        others = [] if everything else [each for each in group["blocked_sites"] or [] if each not in chosen]
        group["blocked_sites"] = [*others, *(chosen if block else [])] or None

    what = "any site" if everything else ", ".join(map(sites.title, chosen))
    return _change(name, change, f"can't reach {what}" if block else f"isn't kept from {what} any more", sites_too=True)
