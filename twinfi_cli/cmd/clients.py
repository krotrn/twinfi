"""clients: list, disconnect/block, unblock, rate-limit, data cap, name."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from .. import state as state_store
from .. import units
from ..config import model, store, validate, window
from ..core import lock, output
from ..core.errors import SetupError, UsageError
from ..net import clients, usage
from ..schema import ClientJson
from ..services import hotspot, watch
from ..state import HotspotState
from . import config as config_cmd
from .args import Args, required


def print_clients(items: List[ClientJson], active: bool) -> None:
    output.head("twinfi — Connected clients")
    output.blank()
    if not active:
        output.info("The hotspot is not running.")
    elif not items:
        output.info("No clients connected.")
    else:
        output.detail(
            f"{'DEVICE':<20} {'MAC':<18} {'IP':<16} {'DOWN':>9} {'UP':>9} {'USED':>9} {'SIGNAL':<7} {'TIME':<10} LIMIT"
        )
        for c in items:
            output.detail(_client_row(c))
    output.blank()


def _client_row(c: ClientJson) -> str:
    """DOWN and UP: this connection's; USED: both ways since the hotspot started (see ClientJson)."""
    limit = f"{c['limit_kbps']} Kbps" if c["limit_kbps"] else "-"
    return (
        f"{(c['name'] or c['hostname'] or '-')[:20]:<20} {c['mac']:<18} {c['ip'] or '-':<16} "
        f"{units.data_size(c['download_bytes']) or '-':>9} {units.data_size(c['upload_bytes']) or '-':>9} "
        f"{units.data_size(c['used_bytes']) or '-':>9} "
        f"{units.signal_quality(c['signal_dbm']) or '-':<7} {units.duration(c['connected_seconds']) or '-':<10} {limit}"
        + (" (data cap)" if c["capped"] else "")
        + (" (paused)" if c["paused"] else "")
    )


def cmd_clients(args: Args) -> int:
    action = args.action or "list"
    if action == "list":
        _list(args.json)
        return 0
    if action == "name":
        return _name(args.client, args.name)
    if action == "guest":
        return _guest(args.client, args.length)
    if action == "downtime":
        return _downtime(args.client, args.window, args.days)
    if action == "screentime":
        return _screen_time(args.client, args.length)
    if action in ("cap", "uncap", "pause", "resume"):
        return _saved_change(action, required(args.client, "the client (MAC, IP or hostname)"), args)
    change = _CHANGES.get(action)
    if change is None:
        raise UsageError(f"Unknown clients action: {action}")
    client = required(args.client, "the client (MAC, IP or hostname)")
    with lock.command_lock("clients"):
        running = hotspot.current()
        if running is None and action in ("unblock", "limit", "unlimit"):
            return _change_saved(action, client, args.kbps)
        st = hotspot.with_running_state("Managing clients")
        target = clients.resolve(clients.list_clients(st, store.load()["device_names"]), client)
        change(st, target.mac, args)
    return 0


def _name(client: Optional[str], name: Optional[str]) -> int:
    """Name a device, forget its name, or (with no device) list the names."""
    if client is None:
        names = store.load()["device_names"]
        for mac, given in names.items():
            output.detail(f"{mac}  {given}")
        if not names:
            output.info("No devices are named. Name one with: sudo twinfi clients name MAC NAME")
        return 0
    hotspot.require_root("Naming devices")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        changed = hotspot.remember_name(mac, name)
    if name is not None:
        output.ok(f"{mac} is now called {validate.device_name(name)}")
    elif changed:
        output.ok(f"Forgot the name of {mac}")
    else:
        output.info(f"{mac} had no name.")
    return 0


def _saved_change(action: str, client: str, args: Args) -> int:
    if action in ("pause", "resume"):
        return _pause(client, action == "pause")
    return _cap(client, required(args.size, "the size") if action == "cap" else None)


def _pause(client: str, pause: bool) -> int:
    """Take the internet from a device until it is resumed, or give it back."""
    hotspot.require_root("Pausing devices")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        running = hotspot.current()
        profile = running.profile if running else None
        changed = hotspot.remember_paused(mac, pause, profile)
        failed = hotspot.sync_paused()[2].get(mac)
        if pause and failed and changed:  # don't claim, now or at the next start, what can't be done
            hotspot.remember_paused(mac, False, profile)
        settings = model.profile_or_active(store.load(), profile)
        when = (settings["client_downtime"] or {}).get(mac)
        minutes = (settings["client_screen_time"] or {}).get(mac)
        spent = hotspot.screen_time_today().get(mac, 0)
    if pause and failed:
        raise SetupError(failed, hints=["Needs tc flower support in the kernel (cls_flower, act_police)."])
    if pause:
        output.ok(f"Paused {mac}: it has no internet until you resume it")
    elif changed:
        output.ok(f"{mac} has internet again")
    else:
        output.info(f"{mac} wasn't paused.")
    if not pause and when:
        output.info(f"It still has downtime: no internet {when}.")
    if not pause and minutes is not None and spent >= minutes * 60:
        output.info("Its screen time for today is used up: no internet until midnight.")
    return 0


def _downtime(client: Optional[str], times: Optional[str], days: Optional[str]) -> int:
    """Set when a device has no internet (``times`` "21:00-07:00"; "off": never), or list the devices'."""
    if client is None:
        running = hotspot.current()
        found = model.profile_or_active(store.load(), running.profile if running else None)["client_downtime"] or {}
        for mac, saved in found.items():
            output.detail(f"{mac}  no internet {saved}")
        if not found:
            output.info("No device has downtime. Set it with: sudo twinfi clients downtime DEVICE 21:00-07:00")
        return 0
    text = required(times, "the times, such as 21:00-07:00 (or off)")
    when = None if text.strip().lower() == "off" else str(window.parse(text, days))
    hotspot.require_root("Setting downtime")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        running = hotspot.current()
        changed = hotspot.remember_downtime(mac, when, running.profile if running else None)
        message = hotspot.apply_paused()
    if when is not None:
        output.ok(f"{mac} has no internet {when}")
    elif changed:
        output.ok(f"{mac} has no downtime any more")
    else:
        output.info(f"{mac} had no downtime.")
    if message:
        output.info(message)
    config_cmd.warn_unwatched(["client_downtime"] if when else [])
    return 0


def _screen_time(client: Optional[str], length: Optional[str]) -> int:
    """Set how long a device has internet each day (``length`` "2h"; "off": no limit), or list the devices'."""
    if client is None:
        running = hotspot.current()
        settings = model.profile_or_active(store.load(), running.profile if running else None)
        found, spent = settings["client_screen_time"] or {}, hotspot.screen_time_today()
        for mac, limit in found.items():
            output.detail(f"{mac}  {units.duration(limit * 60)} a day, {units.duration(spent.get(mac, 0))} used today")
        if not found:
            output.info("No device has a screen time. Set it with: sudo twinfi clients screentime DEVICE 2h")
        return 0
    text = required(length, "how long a day, such as 2h (or off)")
    minutes = None if text.strip().lower() == "off" else validate.screen_time(text)
    hotspot.require_root("Setting screen time")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        running = hotspot.current()
        changed = hotspot.remember_screen_time(mac, minutes, running.profile if running else None)
        message = hotspot.apply_paused()
    if minutes is not None:
        output.ok(f"{mac} has {units.duration(minutes * 60)} of internet a day, then none until midnight")
    elif changed:
        output.ok(f"{mac} has no screen time any more")
    else:
        output.info(f"{mac} had no screen time.")
    if message:
        output.info(message)
    config_cmd.warn_unwatched(["client_screen_time"] if minutes else [])
    return 0


def _cap(client: str, size: Optional[str]) -> int:
    """Give a device its own data cap (``size``: "500MB", "off"), or (None) the profile's again.
    Saved in the running hotspot's profile, else the active one; the watcher follows it."""
    mb = (validate.data_cap(size) or 0) if size is not None else None
    hotspot.require_root("Setting data caps")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        running = hotspot.current()
        changed = hotspot.remember_cap(mac, mb, running.profile if running else None)
    if mb is None:
        if changed:
            output.ok(f"{mac} has the profile's data_cap again")
        else:
            output.info(f"{mac} had no cap of its own.")
    else:
        output.ok(f"{mac} may use {units.megabytes(mb)}, then it is slowed" if mb else f"{mac} has no data cap")
    config_cmd.warn_unwatched(["client_caps"] if mb else [])
    return 0


def _guest(client: Optional[str], length: Optional[str]) -> int:
    """Give a device a guest pass for ``length`` ("3h"; "off": call it off), or list the passes."""
    if client is None:
        running = hotspot.current()
        passes = model.profile_or_active(store.load(), running.profile if running else None)["guest_passes"] or {}
        for mac, ends in passes.items():
            output.detail(f"{mac}  until {units.moment(ends)}")
        if not passes:
            output.info("No guest passes. Give one with: sudo twinfi clients guest DEVICE 3h")
        return 0
    text = required(length, "how long, such as 3h (or off)")
    off = text.strip().lower() == "off"
    until = None if off else datetime.now(timezone.utc) + timedelta(minutes=validate.pass_length(text))
    hotspot.require_root("Giving guest passes")
    with lock.command_lock("clients"):
        mac = _mac_of(client)
        running = hotspot.current()
        changed = hotspot.give_pass(mac, until, running.profile if running else None)
    if until is None:
        if changed:
            output.ok(f"Called off the guest pass of {mac}")
        else:
            output.info(f"{mac} had no guest pass.")
        return 0
    output.ok(f"{mac} may use the hotspot until {units.moment(until.isoformat())}; then it is blocked")
    config_cmd.warn_unwatched(["guest_passes"])
    return 0


def _mac_of(client: str) -> str:
    """The MAC of ``client``: a MAC address, or a connected device's IP or name."""
    try:
        return validate.mac(client)
    except UsageError:
        pass
    running = hotspot.current()
    if running is None:
        raise UsageError("Name a device by its MAC address while the hotspot is off.")
    return clients.resolve(clients.list_clients(running, store.load()["device_names"]), client).mac


def _list(as_json: bool) -> None:
    data = hotspot.status()
    if as_json:
        print(json.dumps(data["clients"], indent=2))
    else:
        print_clients(data["clients"], data["active"])


# Changes to a running hotspot. Each is saved in the state before the profile, so a
# failed profile save can't leave hostapd or tc holding something the state doesn't know.


def _disconnect(st: HotspotState, mac: str, args: Args) -> None:
    clients.disconnect(st, mac, block=args.block)
    state_store.save(st)
    if args.block:
        hotspot.remember_block(mac, True, st.profile)
    output.ok(f"{'Blocked' if args.block else 'Disconnected'} {mac}")


def _unblock(st: HotspotState, mac: str, args: Args) -> None:
    clients.unblock(st, mac)
    state_store.save(st)
    hotspot.remember_block(mac, False, st.profile)
    output.ok(f"Unblocked {mac}")


def _limit(st: HotspotState, mac: str, args: Args) -> None:
    kbps = _kbps(args.kbps)
    speed = clients.apply_kbps(st, mac, kbps)
    state_store.save(st)
    hotspot.remember_limit(mac, kbps, st.profile)
    output.ok(f"Limited {mac} to {kbps} Kbps")
    _say_capped(st, mac, speed if speed != kbps else None)


def _unlimit(st: HotspotState, mac: str, args: Args) -> None:
    had = mac in st.client_limits
    speed = clients.apply_kbps(st, mac, None)
    state_store.save(st)
    if hotspot.remember_limit(mac, None, st.profile) or had:
        output.ok(f"Removed the limit for {mac}")
    else:
        output.info(f"{mac} had no limit.")
    _say_capped(st, mac, speed)


def _say_capped(st: HotspotState, mac: str, speed: Optional[int]) -> None:
    """``speed``: what ``mac`` runs at instead of its own limit, because of the data_cap."""
    if speed is not None:
        until = usage.slowed_until(watch.data_cap_period(st))
        output.info(f"{mac} is past the data cap, so it stays at {speed} Kbps {until}.")


_CHANGES: Dict[str, Callable[[HotspotState, str, Args], None]] = {
    "disconnect": _disconnect,
    "unblock": _unblock,
    "limit": _limit,
    "unlimit": _unlimit,
}


def _kbps(value: Optional[int]) -> int:
    if value is None:
        raise UsageError("A limit in Kbps is required.")
    return validate.kbps(str(value))


def _change_saved(action: str, client: str, kbps: Optional[int]) -> int:
    """Unblock or (un)limit while the hotspot is off: only the active profile's saved settings change."""
    hotspot.require_root("Managing clients")
    try:
        mac = validate.mac(client)
    except UsageError:
        raise UsageError(
            "Saved blocks and limits are kept by MAC address; name the device by its MAC.",
            hints=["See saved blocks and limits with: twinfi config"],
        ) from None
    if action == "unblock":
        if hotspot.remember_block(mac, False):
            output.ok(f"Unblocked {mac}")
        else:
            output.info(f"{mac} wasn't blocked.")
    elif action == "limit":
        limit = _kbps(kbps)
        hotspot.remember_limit(mac, limit)
        output.ok(f"Limited {mac} to {limit} Kbps from the next start")
    elif hotspot.remember_limit(mac, None):
        output.ok(f"Removed the limit for {mac}")
    else:
        output.info(f"{mac} had no limit.")
    return 0
