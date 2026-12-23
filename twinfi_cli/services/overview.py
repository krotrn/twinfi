"""What the hotspot looks like now: ``twinfi status`` and how phones join."""

from __future__ import annotations

from datetime import timedelta
from typing import Mapping, Optional, Sequence

from .. import state as state_store
from ..config import model, store
from ..hw import interfaces
from ..net import clients, usage
from ..schema import ClientJson, Config, Join, JoinStatus, Status
from ..state import HotspotState
from . import autostart, lifecycle, schedule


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
    used = dict(counted)
    for client in connected:
        if client["used_bytes"] is not None:
            used[client["mac"]] = max(used.get(client["mac"], 0), client["used_bytes"])
    return sum(used.values()) if used else None


def status() -> Status:
    st = state_store.load()
    live = st if st is not None and lifecycle.is_alive(st) else None
    config = store.load()
    counted = usage.by_device(state_store.load_usage()) if live else {}
    connected = [c.to_dict() for c in clients.list_clients(live, config["device_names"], counted)] if live else []
    return {
        "active": live is not None,
        "stale": st is not None and live is None,
        "hotspot": live.to_dict() if live else None,
        "clients": connected,
        "idle_stop_at": idle_stop_at(live, config) if live else None,
        "data_used_bytes": data_used(counted, connected) if live else None,
        "interfaces": [interfaces.to_json(i) for i in interfaces.list_wifi_interfaces()],
        "autostart": autostart.info(),
        "schedule": schedule.info(),
        "config": {
            **model.settings_of(config),
            "active_profile": model.active_name(config),
            "profiles": model.profile_names(config),
            "device_names": config["device_names"],
        },
    }
