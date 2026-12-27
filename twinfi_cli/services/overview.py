"""What the hotspot looks like now: ``twinfi status`` and how phones join."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .. import __version__
from .. import state as state_store
from ..config import model, store
from ..config.groups import with_groups
from ..hw import interfaces
from ..net import adlist, clients, usage
from ..schema import CapDay, ClientJson, Config, Join, JoinStatus, Status
from ..state import HotspotState
from . import autostart, lifecycle, nopassword, schedule, vpn


def join_details(config: Config) -> Optional[JoinStatus]:
    """Name, password and hidden flag phones use to join, or None before a password exists.

    While the hotspot runs, those of the running network (the profile may have
    changed since), with ``"restart_needed"`` set when the profile no longer matches.
    Root only: it reads the password.
    """
    saved: Optional[Join] = None
    if config["password"]:
        saved = {"ssid": config["ssid"], "password": config["password"], "hidden": config["hidden"]}
    running = state_store.load_join() if lifecycle.current() is not None else None
    if running is None:
        return None if saved is None else {**saved, "restart_needed": False}
    return {**running, "restart_needed": saved is not None and saved != running}


def idle_stop_at(live: HotspotState, config: Config) -> Optional[str]:
    """When the watcher will stop ``live`` for want of devices, by what it recorded; None: it won't."""
    minutes = model.profile_or_active(config, live.profile)["idle_stop"]
    since = state_store.load_idle_since() if minutes else None
    return (since + timedelta(minutes=minutes)).isoformat() if since and minutes else None


def data_used(counted: Mapping[str, int], connected: Sequence[ClientJson]) -> Optional[int]:
    """Bytes all devices used since the start: what the watcher ``counted`` (MAC -> bytes),
    with the ``connected`` devices' own figures where they're higher; None if neither says."""
    used = _used_by_device(counted, connected)
    return sum(used.values()) if used else None


def _used_by_device(counted: Mapping[str, int], connected: Sequence[ClientJson]) -> Dict[str, int]:
    used = dict(counted)
    for client in connected:
        if client["used_bytes"] is not None:
            used[client["mac"]] = max(used.get(client["mac"], 0), client["used_bytes"])
    return used


MIDNIGHT_GRACE = timedelta(minutes=2)  # by then a watcher has noted the new day


def _now() -> datetime:
    return datetime.now().astimezone()


def _used_today(used: Mapping[str, int], day: Optional[CapDay]) -> Optional[int]:
    """What the devices of ``used`` (MAC -> bytes since the start) used since midnight, by the
    watcher's note of the ``day``; None if there is none for today."""
    if day is None or not used:
        return None
    now = _now()
    if day["day"] >= now.date().isoformat():
        return sum(max(count - day["base"].get(mac, 0), 0) for mac, count in used.items())
    just_past_midnight = (now - MIDNIGHT_GRACE).date() < now.date()
    return 0 if just_past_midnight and day["day"] == (now - MIDNIGHT_GRACE).date().isoformat() else None


def count_caps(config: Config, live: HotspotState, connected: Sequence[clients.Client]) -> None:
    """Fill in each device's data cap, its own or else the profile's, and what it used of it: since
    the start, or since midnight with data_cap_period=daily (None if no watcher counted today)."""
    settings = model.profile_or_active(config, live.profile)
    own = settings["client_caps"] or {}
    daily = settings["data_cap_period"] == "daily"
    day = state_store.load_cap_day() if daily else None
    for client in connected:
        cap = own.get(client.mac, settings["data_cap"])
        if not cap:
            continue
        client.cap_bytes = cap * usage.MB
        used = {client.mac: client.used_bytes} if client.used_bytes is not None else {}
        client.cap_used_bytes = _used_today(used, day) if daily else client.used_bytes


def count_screen_time(config: Config, live: HotspotState, connected: Sequence[clients.Client]) -> None:
    """Fill in how long each device with a screen time used the internet today."""
    limits = with_groups(model.profile_or_active(config, live.profile))["client_screen_time"] or {}
    used = state_store.load_screen_time(_now().date()) if limits else {}
    for client in connected:
        if client.mac in limits:
            client.screen_time_seconds = used.get(client.mac, 0)


def total_cap(
    config: Config, live: HotspotState, counted: Mapping[str, int], connected: Sequence[ClientJson]
) -> Tuple[Optional[int], Optional[int]]:
    """The total_cap in bytes, and what all devices used of it, as :func:`count_caps`; None where there is none."""
    settings = model.profile_or_active(config, live.profile)
    if not settings["total_cap"]:
        return None, None
    daily = settings["data_cap_period"] == "daily"
    used = _used_by_device(counted, connected)
    return settings["total_cap"] * usage.MB, (
        _used_today(used, state_store.load_cap_day()) if daily else data_used(counted, connected)
    )


def status() -> Status:
    st = state_store.load()
    live = st if st is not None and lifecycle.is_alive(st) else None
    config = store.load()
    counted = usage.by_device(state_store.load_usage()) if live else {}
    found = clients.list_clients(live, config["device_names"], counted) if live else []
    if live:
        count_caps(config, live, found)
        count_screen_time(config, live, found)
        seen = state_store.load_people_seen() or {}
        for client in found:
            client.person = seen.get(client.mac)
    connected = [client.to_dict() for client in found]
    cap, cap_used = total_cap(config, live, counted, connected) if live else (None, None)
    return {
        "version": __version__,
        "active": live is not None,
        "stale": st is not None and live is None,
        "settings_lost": store.needs_someone(),
        "hotspot": live.to_dict() if live else None,
        "clients": connected,
        "idle_stop_at": idle_stop_at(live, config) if live else None,
        "data_used_bytes": data_used(counted, connected) if live else None,
        "total_cap_bytes": cap,
        "total_cap_used_bytes": cap_used,
        "ad_list": adlist.info(),
        "vpn": vpn.vpn_info(config, live),
        "vpns": vpn.available_vpns(),
        "interfaces": [interfaces.to_json(i) for i in interfaces.list_wifi_interfaces()],
        "autostart": autostart.info(),
        "without_asking": nopassword.is_on(),
        "schedule": schedule.info(),
        "config": {
            **model.settings_of(config),
            "active_profile": model.active_name(config),
            "profiles": model.profile_names(config),
            "configured": store.configured(config),
            "device_names": config["device_names"],
        },
    }
