"""The running hotspot's lifecycle: whether it is up, and stopping it.

The types every part of the service layer shares (:class:`StartOptions`,
:class:`StartResult`) live here too; starting is :mod:`.starting`.
"""

from __future__ import annotations

import copy
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, Optional, Tuple

from .. import state as state_store
from ..config import model, store
from ..core import fsutil, lock, output, paths
from ..core.errors import AlreadyRunning, PermissionDenied, SettingsLost, SetupError, TwinfiError
from ..net import clients, firewall, iface, ipv6, phoneport, sitefilter, strategies, vpnwall
from ..net.strategies import Strategy, hostapd_ap, nm_hotspot, p2p_group, sharing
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
    # No one asked for this start now, whether or not it gives way to `twinfi stop`: at boot, after sleep, a
    # watcher's. It doesn't take the defaults for settings that are damaged.
    unattended: bool = False
    # A restart someone asked for: a hotspot that kept devices to a VPN doesn't come back without its settings.
    restart: bool = False
    # The WiFi this computer was on before, for when it is lost now (see rejoin.py); "": it waited for any, in vain.
    wifi: Optional[str] = None


class StartRefused(SetupError):
    """A start no one asked for was refused: the settings it would need are damaged or gone."""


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


def last_stop() -> Optional[Tuple[int, int]]:
    """Which :func:`request_stop` holds, None if none does: a start that waits compares it, since another
    one meanwhile is meant for it."""
    try:
        found = paths.STOP_REQUEST.stat()
    except OSError:
        return None
    return found.st_ino, found.st_mtime_ns


def settings_lost(st: Optional[HotspotState]) -> bool:
    """Are devices of the hotspot ``st`` kept to a VPN, and the settings that say so damaged or gone? Then it
    stays as it is, or stops: the defaults, or another profile, would let them past the VPN."""
    if vpnwall.remembered() is None:
        return False
    return store.lost() or (st is not None and st.profile is not None and st.profile not in store.load()["profiles"])


def require_settings() -> None:
    """SettingsLost if they are that kept devices to a VPN, whether the hotspot runs, died or was stopped: the
    defaults with one change would pass for settings someone chose."""
    if store.wall_lost() or settings_lost(state_store.load()):
        raise SettingsLost(taken_down=vpnwall.remembered() is None)


@contextmanager
def changing(action: str) -> Iterator[None]:
    """The command lock, for a command that changes settings or the hotspot that runs. SettingsLost as
    require_settings, which has to be asked again now: they may be lost since the command began to wait."""
    with lock.command_lock(action), firewall.one_look():
        require_settings()
        yield


def make_way(opts: StartOptions) -> None:
    """Before someone's start saves settings of its own: if those there were are lost, take what is left, as the
    start would. SettingsLost if the hotspot they were for still runs."""
    with lock.command_lock("start"):
        try:
            require_settings()
        except SettingsLost:
            if opts.unattended or opts.automatic or current() is not None:
                raise
            reap_stale()
            begin_anew(opts)


def begin_anew(opts: StartOptions) -> None:
    """Someone starts a hotspot, if need be with the defaults: it is by its settings again who is kept to a VPN."""
    if model.profile_or_active(load_settings(opts), opts.profile)["vpn"] is None:
        vpnwall.forget()
    store.begin_anew()


def refuse_without_settings(opts: StartOptions) -> None:
    """StartRefused, with nothing trying again, if the start ``opts``, which no one asked for, would take
    the defaults or another profile for settings that are damaged, or that kept devices to a VPN."""
    gone = opts.profile is not None and model.active_name(load_settings(opts)) != opts.profile
    if store.needs_someone() or (gone and paths.HAD_WALL.exists()):
        request_stop()
        raise StartRefused(
            "The hotspot isn't started by itself: its settings are damaged or gone.",
            hints=["Put them back: sudo twinfi restore FILE", "Or start it with what is left: sudo twinfi start"],
        )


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
    _take_down_vpn()
    state_store.clear()


def _clean_up_killed_start() -> None:
    """Undo what a start that was killed before it saved its state left behind, whatever its method.

    Without a state there is no record of what ran: each part removes only what
    twinfi's own files (pidfiles, journals, configs) say it started. SetupError if
    the network stays on the air with devices that go through the VPN.
    """
    phoneport.close_port()
    wall = vpnwall.remembered()
    ap = wall["ap"] if wall is not None else None
    ipv6.clean_up()
    firewall.clean_up()
    sharing.clean_up()
    hostapd_ap.clean_up()
    if ap is not None:
        p2p_group.clean_up(ap)
    nm_hotspot.clean_up(ap)
    vpnwall.fall()  # last: until then the hotspot may still let devices in


def _take_down_vpn() -> None:
    """What sends devices through the VPN, now that there is no hotspot for them to be on; SetupError if there is."""
    vpnwall.fall()
    sitefilter.clean_up()  # their DNS, where NetworkManager runs the hotspot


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
        _take_down(st)
        return st


def stop_if(seen: HotspotState, still: Callable[[HotspotState], bool]) -> bool:
    """Stop the hotspot as `twinfi stop` would, so nothing restarts it, if it is the one ``seen`` and ``still``
    holds now that no other command runs: what a watcher saw may have been put right. True if it did."""
    require_root("Stopping the hotspot")
    with lock.command_lock("stop"):
        st = state_store.load()
        if st is None or st.started_at != seen.started_at or not still(st):
            return False
        request_stop()
        _take_down(st)
        return True


def _take_down(st: HotspotState) -> None:
    _clear_filters(st)
    strategies.for_state(st).stop(st)
    phoneport.close_port()
    _take_down_vpn()
    state_store.clear()


def current() -> Optional[HotspotState]:
    """The running hotspot, or None (also when the recorded one has died)."""
    st = state_store.load()
    return st if st is not None and is_alive(st) else None
