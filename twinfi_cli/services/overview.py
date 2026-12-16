"""What the hotspot looks like now: ``twinfi status`` and how phones join."""

from __future__ import annotations

from typing import Optional

from .. import state as state_store
from ..config import model, store
from ..hw import interfaces
from ..net import clients
from ..schema import Config, Join, JoinStatus, Status
from . import autostart, lifecycle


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


def status() -> Status:
    st = state_store.load()
    live = st if st is not None and lifecycle.is_alive(st) else None
    config = store.load()
    return {
        "active": live is not None,
        "stale": st is not None and live is None,
        "hotspot": live.to_dict() if live else None,
        "clients": [c.to_dict() for c in clients.list_clients(live)] if live else [],
        "interfaces": [interfaces.to_json(i) for i in interfaces.list_wifi_interfaces()],
        "autostart": autostart.info(),
        "config": {
            **model.settings_of(config),
            "active_profile": model.active_name(config),
            "profiles": model.profile_names(config),
        },
    }
