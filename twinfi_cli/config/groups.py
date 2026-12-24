"""Groups of devices ("Kids"): an internet pause, downtime, screen time and blocked sites set once for all.

A device is in one group at most. Its own downtime and screen time go before the group's; it has
no internet while either is paused, and reaches none of the sites that either blocks.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Mapping, Optional, Sequence, TypeVar

from ..core.errors import UsageError
from ..schema import DeviceGroup, Settings
from . import validate

T = TypeVar("T")
Change = Callable[[DeviceGroup], object]


def new() -> DeviceGroup:
    return {"devices": [], "paused": False, "downtime": None, "screen_time": None, "blocked_sites": None}


def read(val: object) -> Optional[Dict[str, DeviceGroup]]:
    """The groups in a settings file, without what isn't valid in them; a device stays in the first."""
    found: Dict[str, DeviceGroup] = {}
    seen: List[str] = []
    for name, group in val.items() if isinstance(val, dict) else ():
        title = _valid(name, validate.group)
        if title is None or not isinstance(group, dict) or find(found, title) is not None:
            continue
        fields: Mapping[str, object] = group
        members = fields.get("devices")
        devices = [_valid(mac, validate.mac) for mac in members] if isinstance(members, list) else []
        kept = [mac for mac in _unique(devices) if mac is not None and mac not in seen]
        seen += kept
        blocked = fields.get("blocked_sites")
        chosen = [_valid(site, validate.site_list) for site in blocked] if isinstance(blocked, list) else []
        found[title] = {
            "devices": kept,
            "paused": fields.get("paused") is True,
            "downtime": _valid(fields.get("downtime"), validate.downtime),
            "screen_time": _valid(fields.get("screen_time"), validate.screen_time),
            "blocked_sites": _unique([site for each in chosen for site in each or []]) or None,
        }
    return found or None


def _unique(items: Sequence[T]) -> List[T]:
    return [item for i, item in enumerate(items) if item not in items[:i]]


def _valid(val: object, check: Callable[[str], T]) -> Optional[T]:
    try:
        return check(str(val)) if val is not None else None
    except UsageError:
        return None


def find(groups: Optional[Mapping[str, DeviceGroup]], name: str) -> Optional[str]:
    """The group ``name`` (any case), as saved."""
    return next((each for each in groups or {} if each.casefold() == name.strip().casefold()), None)


def named(groups: Optional[Mapping[str, DeviceGroup]], name: str) -> str:
    """:func:`find`; UsageError without one."""
    found = find(groups, name)
    if found is None:
        raise UsageError(f"There is no group called '{name}'.", hints=["List them: twinfi groups"])
    return found


def of_device(groups: Optional[Mapping[str, DeviceGroup]], mac: str) -> Optional[str]:
    """The name of the group that ``mac`` is in."""
    return next((name for name, group in (groups or {}).items() if mac in group["devices"]), None)


def with_groups(profile: Settings) -> Settings:
    """``profile`` with what holds for each device by its group in the settings of the devices."""
    groups = profile["device_groups"]
    if not groups:
        return profile
    paused = list(profile["paused_macs"] or [])
    downtime, screen_time = dict(profile["client_downtime"] or {}), dict(profile["client_screen_time"] or {})
    sites = {mac: list(own) for mac, own in (profile["client_blocked_sites"] or {}).items()}
    for group in groups.values():
        for mac in group["devices"]:
            if group["paused"] and mac not in paused:
                paused.append(mac)
            if group["downtime"] is not None:
                downtime.setdefault(mac, group["downtime"])
            if group["screen_time"] is not None:
                screen_time.setdefault(mac, group["screen_time"])
            if group["blocked_sites"]:
                sites[mac] = _unique([*sites.get(mac, []), *group["blocked_sites"]])
    whole = profile.copy()
    whole["paused_macs"], whole["client_downtime"] = paused or None, downtime or None
    whole["client_screen_time"], whole["client_blocked_sites"] = screen_time or None, sites or None
    return whole
