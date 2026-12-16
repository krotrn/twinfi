"""clients: list, disconnect/block, unblock, rate-limit."""

from __future__ import annotations

import json
from typing import Callable, Dict, List, Optional

from .. import state as state_store
from .. import units
from ..config import validate
from ..core import lock, output
from ..core.errors import UsageError
from ..net import clients
from ..schema import ClientJson
from ..services import hotspot
from ..state import HotspotState
from .args import Args, required


def print_clients(items: List[ClientJson], active: bool) -> None:
    output.head("twinfi — Connected clients")
    output.blank()
    if not active:
        output.info("The hotspot is not running.")
    elif not items:
        output.info("No clients connected.")
    else:
        output.detail(f"{'HOSTNAME':<20} {'MAC':<18} {'IP':<16} {'DOWN':>9} {'UP':>9} {'SIGNAL':<7} {'TIME':<10} LIMIT")
        for c in items:
            output.detail(_client_row(c))
    output.blank()


def _client_row(c: ClientJson) -> str:
    limit = f"{c['limit_kbps']} Kbps" if c["limit_kbps"] else "-"
    return (
        f"{(c['hostname'] or '-')[:20]:<20} {c['mac']:<18} {c['ip'] or '-':<16} "
        f"{units.data_size(c['download_bytes']) or '-':>9} {units.data_size(c['upload_bytes']) or '-':>9} "
        f"{units.signal_quality(c['signal_dbm']) or '-':<7} {units.duration(c['connected_seconds']) or '-':<10} {limit}"
    )


def cmd_clients(args: Args) -> int:
    action = args.action or "list"
    if action == "list":
        _list(args.json)
        return 0
    change = _CHANGES.get(action)
    if change is None:
        raise UsageError(f"Unknown clients action: {action}")
    client = required(args.client, "the client (MAC, IP or hostname)")
    with lock.command_lock("clients"):
        running = hotspot.current()
        if _only_saved(action, running):
            return _change_saved(action, client, args.kbps, running)
        st = hotspot.with_running_state("Managing clients")
        target = clients.resolve(clients.list_clients(st), client)
        change(st, target.mac, args)
    return 0


def _list(as_json: bool) -> None:
    data = hotspot.status()
    if as_json:
        print(json.dumps(data["clients"], indent=2))
    else:
        print_clients(data["clients"], data["active"])


def _only_saved(action: str, running: Optional[HotspotState]) -> bool:
    """Is it a change to the saved settings alone? With the hotspot off, or (unblocking)
    with a method that doesn't block devices, there is nothing live to change."""
    if running is None:
        return action in ("unblock", "limit", "unlimit")
    return action == "unblock" and running.method != "hostapd"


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
    clients.set_limit(st, mac, kbps)
    state_store.save(st)
    hotspot.remember_limit(mac, kbps, st.profile)
    output.ok(f"Limited {mac} to {kbps} Kbps")


def _unlimit(st: HotspotState, mac: str, args: Args) -> None:
    cleared = clients.clear_limit(st, mac)
    state_store.save(st)
    if hotspot.remember_limit(mac, None, st.profile) or cleared:
        output.ok(f"Removed the limit for {mac}")
    else:
        output.info(f"{mac} had no limit.")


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


def _change_saved(action: str, client: str, kbps: Optional[int], running: Optional[HotspotState]) -> int:
    """Unblock or (un)limit while the hotspot is off (or unblock while it can't block devices):
    only the profile's saved settings change (the running hotspot's profile, if one runs)."""
    profile = running.profile if running is not None else None
    hotspot.require_root("Managing clients")
    try:
        mac = validate.mac(client)
    except UsageError:
        raise UsageError(
            "Saved blocks and limits are kept by MAC address; name the device by its MAC.",
            hints=["See saved blocks and limits with: twinfi config"],
        ) from None
    if action == "unblock":
        if hotspot.remember_block(mac, False, profile):
            output.ok(f"Unblocked {mac}")
        else:
            output.info(f"{mac} wasn't blocked.")
    elif action == "limit":
        limit = _kbps(kbps)
        hotspot.remember_limit(mac, limit, profile)
        output.ok(f"Limited {mac} to {limit} Kbps from the next start")
    elif hotspot.remember_limit(mac, None, profile):
        output.ok(f"Removed the limit for {mac}")
    else:
        output.info(f"{mac} had no limit.")
    return 0
