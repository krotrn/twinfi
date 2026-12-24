"""The running hotspot's lifecycle: whether it is up, and stopping it.

The types every part of the service layer shares (:class:`StartOptions`,
:class:`StartResult`) live here too; starting is :mod:`.starting`.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from typing import Dict, Optional

from .. import state as state_store
from ..config import model, store
from ..core import fsutil, lock, output, paths
from ..core.errors import AlreadyRunning, PermissionDenied, TwinfiError
from ..net import clients, firewall, iface, ipv6, phoneport, strategies
from ..net.strategies import Strategy, hostapd_ap, sharing
from ..schema import Config
from ..state import HotspotState


def require_root(action: str = "This command") -> None:
    if os.geteuid() != 0:
        raise PermissionDenied(f"{action} needs root.", hints=["Run it with sudo."])


@dataclass
class StartOptions:
    method: Optional[str] = None  # None: the profile's ``method`` setting
    allow_disconnect: bool = False
    wait_sta: float = 0.0
    interface: Optional[str] = None
    basic_radio: bool = False  # plain 20 MHz, whatever the width setting says
    # Start with this profile without making it the active one: an automatic restart
    # keeps the running hotspot's profile even after `twinfi profile use`. None: the active one.
    profile: Optional[str] = None
    # A restart by a watcher, not a start someone asked for: it gives way to `twinfi stop`.
    automatic: bool = False


class StopRequested(TwinfiError):
    """An automatic restart was refused because `twinfi stop` ran meanwhile."""


def request_stop() -> None:
    """Note that the user stopped the hotspot, so no watcher brings it back.

    A watcher may be about to restart it (it saw the hotspot go down while
    ``stop`` took it apart, or it waits for the WiFi). Cleared by the next
    start that isn't automatic.
    """
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.STOP_REQUEST, "", mode=0o644)


def load_settings(opts: StartOptions) -> Config:
    """The configuration a start uses: ``opts.profile``'s settings, else the active profile's.

    Not saved: the active profile stays what it is. An unknown profile, or one with
    no password yet, gives the active one.
    """
    config = store.load()
    name = opts.profile
    profile = config["profiles"].get(name) if name else None
    if not name or name == model.active_name(config) or profile is None or not profile["password"]:
        return config
    config = copy.deepcopy(config)
    model.use_profile(config, name)
    return config


@dataclass
class StartResult:
    state: HotspotState
    strategy: Strategy
    generated_password: Optional[str] = None
    skipped: Dict[str, str] = field(default_factory=dict)


# ── liveness ──────────────────────────────────────────────────────────────────


def is_alive(st: HotspotState) -> bool:
    if not state_store.interface_exists(st.ap_interface):
        return False
    if not iface.is_broadcasting(st.ap_interface):
        return False
    return strategies.for_state(st).daemons_running(st)


def reap_stale() -> None:
    """Clean up after a hotspot that died; AlreadyRunning if one runs.

    With no hotspot recorded, what else is in the run directory (the watcher's
    usage count and idle time, the join details) is an earlier hotspot's, left by
    a watcher that wrote after a stop: the new hotspot must not inherit it.
    """
    st = state_store.load()
    if st is None:
        if not paths.STATE_PATH.exists():  # a damaged file may be a hotspot that still runs
            state_store.clear()
            _clean_up_killed_start()
        return
    if is_alive(st):
        raise AlreadyRunning(
            f"A hotspot is already running on {st.ap_interface} ('{st.ssid}').",
            hints=["Stop it first: sudo twinfi stop"],
        )
    output.warn("Cleaning up a hotspot that stopped unexpectedly.")
    _clear_filters(st)
    strategies.for_state(st).stop(st)
    phoneport.close_port()
    ipv6.clean_up()  # should its state not have said it all
    firewall.clean_up()
    state_store.clear()


def _clean_up_killed_start() -> None:
    """Undo what a start that was killed before it saved its state left behind, whatever its method.

    Without a state there is no record of what ran: each part removes only what
    twinfi's own files (pidfiles, journals, configs) say it started.
    """
    phoneport.close_port()
    ipv6.clean_up()
    firewall.clean_up()
    sharing.clean_up()
    hostapd_ap.clean_up()


# ── stop ──────────────────────────────────────────────────────────────────────


def _clear_filters(st: HotspotState) -> None:
    if (st.client_limits or st.paused or st.block_filters) and state_store.interface_exists(st.ap_interface):
        clients.clear_filters(st)


def stop(started_at: Optional[str] = None) -> Optional[HotspotState]:
    """Stop the hotspot; with ``started_at``, only the one started then, not one started since."""
    require_root("Stopping the hotspot")
    with lock.command_lock("stop"):
        st = state_store.load()
        if st is not None and started_at is not None and st.started_at != started_at:
            return None
        if st is None:
            if not paths.STATE_PATH.exists():  # a damaged file may be a hotspot that still runs
                _clean_up_killed_start()
            return None
        _clear_filters(st)
        strategies.for_state(st).stop(st)
        phoneport.close_port()
        state_store.clear()
        return st


def current() -> Optional[HotspotState]:
    """The running hotspot, or None (also when the recorded one has died)."""
    st = state_store.load()
    return st if st is not None and is_alive(st) else None
