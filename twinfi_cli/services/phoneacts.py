"""What the page for phones shows, and the commands that what it asks for stands for.

Nothing a phone sends reaches a command as it came: a device must be one it was shown, and a value is read as
what it should be and written anew.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from ..config import model, sites, store, validate
from ..core.errors import TwinfiError
from ..schema import Settings, SlowJson, Status, conforms
from . import hotspot

USAGE_DAYS = 30
Shown = Dict[str, object]


class NotOffered(Exception):
    """The page has nothing that asks for this."""


# ── commands ──────────────────────────────────────────────────────────────────


def _name(mac: str, value: str) -> List[str]:
    return ["clients", "name", "--", mac, *([validate.device_name(value)] if value.strip() else [])]


def _limit(mac: str, kbps: str) -> List[str]:
    return ["clients", "limit", mac, str(validate.kbps(kbps))] if kbps else ["clients", "unlimit", mac]


def _cap(mac: str, megabytes: str) -> List[str]:
    """ "0": no cap for it; "": the same as every device."""
    if not megabytes:
        return ["clients", "uncap", mac]
    size = validate.data_cap(megabytes) if megabytes != "0" else None
    return ["clients", "cap", mac, f"{size}MB" if size else "off"]


def _screen_time(mac: str, minutes: str) -> List[str]:
    return ["clients", "screentime", mac, f"{validate.screen_time(minutes)}m" if minutes else "off"]


_DEVICE: Dict[str, Callable[[str, str], List[str]]] = {
    "pause": lambda mac, _: ["clients", "pause", mac],
    "resume": lambda mac, _: ["clients", "resume", mac],
    "block": lambda mac, _: ["clients", "disconnect", "--block", mac],
    "unblock": lambda mac, _: ["clients", "unblock", mac],
    "name": _name,
    "limit": _limit,
    "cap": _cap,
    "screentime": _screen_time,
    "block_site": lambda mac, site: ["sites", "block", "--device", mac, "--", sites.site(site)],
    "unblock_site": lambda mac, site: ["sites", "unblock", "--device", mac, "--", sites.site(site)],
}
_EVERYONE: Dict[str, Callable[[str], List[str]]] = {
    "block_site": lambda site: ["sites", "block", "--", sites.site(site)],
    "unblock_site": lambda site: ["sites", "unblock", "--", sites.site(site)],
    "block_ads": lambda _: ["sites", "ads", "on"],
    "allow_ads": lambda _: ["sites", "ads", "off"],
    "guest_off": lambda _: ["guest", "off"],
    "vpn_off": lambda _: ["vpn", "off"],
    "vpn_all": lambda _: ["vpn", "on", "--all"],
}


def for_device(action: object, mac: str, value: object) -> List[str]:
    make = _DEVICE.get(action) if isinstance(action, str) else None
    if make is None:
        raise NotOffered
    return make(mac, value if isinstance(value, str) else "")


def for_everyone(action: object, value: object, devices: Sequence[str]) -> List[str]:
    """``devices``: those the page shows."""
    text = value if isinstance(value, str) else ""
    if action == "vpn_only":
        chosen = list(dict.fromkeys(text.split(",")))
        if not all(mac in devices for mac in chosen):
            raise NotOffered
        return ["vpn", "on", "--only", *chosen]
    make = _EVERYONE.get(action) if isinstance(action, str) else None
    if make is None:
        raise NotOffered
    return make(text)


# ── what the page shows ───────────────────────────────────────────────────────


def overview(own: str) -> Shown:
    """``own``: the MAC address of the phone that asks."""
    status = hotspot.status()
    running = status["hotspot"]
    config = model.profile_or_active(store.load(), running["profile"] if running else None)
    guest = running["guest"] if running else None
    return {
        "ssid": running["ssid"] if running else None,
        "used_bytes": status["data_used_bytes"],
        "guest": guest["ssid"] if guest else None,
        "devices": _devices(status, config, own),
        "vpn": _vpn(status),
        "ads": config["block_ads"],
        "sites": _titled(config["blocked_sites"]),
        "services": _titled(sites.SERVICES),
    }


def _titled(chosen: Optional[Iterable[str]]) -> List[Shown]:
    return [{"site": site, "title": sites.title(site)} for site in chosen or []]


def _devices(status: Status, config: Settings, own: str) -> List[Shown]:
    """The devices connected, and those blocked."""
    names = status["config"]["device_names"]
    running = status["hotspot"]

    def saved(mac: str) -> Shown:
        return {
            "limit_kbps": (config["client_limits"] or {}).get(mac),
            "cap_mb": (config["client_caps"] or {}).get(mac),
            "screen_time": (config["client_screen_time"] or {}).get(mac),
            "sites": _titled((config["client_blocked_sites"] or {}).get(mac)),
            "named": names.get(mac, ""),
        }

    found: List[Shown] = [
        {
            "mac": client["mac"],
            "name": client["name"] or client["hostname"] or client["person"] or client["mac"],
            "you": client["mac"] == own,
            "paused": client["paused"],
            "resumable": client["mac"] in (config["paused_macs"] or []),  # not its downtime, or its group
            "blocked": False,
            "guest": client["guest"],
            "used_bytes": client["used_bytes"],
            **saved(client["mac"]),
        }
        for client in status["clients"]
    ]
    here = {str(device["mac"]) for device in found}
    blocked: List[str] = [*(config["blocked_macs"] or []), *(running["blocked"] if running else [])]
    for mac in dict.fromkeys(blocked):
        if mac not in here:
            nothing = {"you": False, "paused": False, "resumable": False, "guest": False, "used_bytes": None}
            found.append({"mac": mac, "name": names.get(mac, mac), "blocked": True, **nothing, **saved(mac)})
    return found


def _vpn(status: Status) -> Shown:
    vpn, names = status["vpn"], status["config"]["device_names"]
    return {
        "on": vpn is not None,
        "up": vpn is not None and vpn["state"] == "on",
        "problem": vpn["problem"] if vpn else None,
        # Those chosen may be away: the page has to keep them.
        "devices": [{"mac": mac, "name": names.get(mac, mac)} for mac in vpn["devices"]]
        if vpn and vpn["devices"] is not None
        else None,
        "any": bool(status["vpns"]),  # there is one to turn on
    }


def shown_macs(own: str) -> Dict[str, str]:
    """MAC -> name of the devices the page shows."""
    status = hotspot.status()
    running = status["hotspot"]
    config = model.profile_or_active(store.load(), running["profile"] if running else None)
    return {str(device["mac"]): str(device["name"]) for device in _devices(status, config, own)}


def chosen_for_vpn() -> List[str]:
    vpn = hotspot.status()["vpn"]
    return list(vpn["devices"] or []) if vpn else []


def _document(printed: str) -> object:
    try:
        return json.loads(printed)
    except ValueError:
        return None


def usage(printed: str, today: date) -> Shown:
    """``printed`` by ``usage --json``: what each device used on each of the last days, the oldest first."""
    history = _document(printed)
    if not isinstance(history, dict):
        raise TwinfiError("The usage can't be read.")
    names = {
        **store.load()["device_names"],
        **{c["mac"]: c["name"] or c["hostname"] for c in hotspot.status()["clients"]},
    }
    days = [(today - timedelta(days=back)).isoformat() for back in reversed(range(USAGE_DAYS))]
    used: Dict[str, List[int]] = {}
    for at, day in enumerate(days):
        for mac, count in (history.get(day) or {}).items():
            used.setdefault(mac, [0] * USAGE_DAYS)[at] = count
    ordered = sorted(used, key=lambda mac: (-sum(used[mac]), mac))
    return {"days": days, "devices": [{"name": names.get(mac) or mac, "bytes": used[mac]} for mac in ordered]}


def slowness(printed: str) -> Shown:
    """``printed`` by ``why-slow --json``, without what is meant for the computer."""
    found = _document(printed)
    if not conforms(found, SlowJson):
        raise TwinfiError("The answer can't be read.")
    speed = found["speed"]
    return {
        "findings": [{key: each[key] for key in ("title", "detail", "fix")} for each in found["findings"]],
        "internet_mbps": speed["internet_mbps"] if speed else None,
        "problem": speed["problem"] if speed else None,
    }
