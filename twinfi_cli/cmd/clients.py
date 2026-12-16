"""clients: list, disconnect/block, unblock, rate-limit."""

from __future__ import annotations

import json
from typing import List, Optional

from .. import state as state_store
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
        output.detail(f"{'HOSTNAME':<20} {'MAC':<18} {'IP':<16} LIMIT")
        for c in items:
            limit = f"{c['limit_kbps']} Kbps" if c.get("limit_kbps") else "-"
            output.detail(f"{(c['hostname'] or '-')[:20]:<20} {c['mac']:<18} {c['ip'] or '-':<16} {limit}")
    output.blank()


def cmd_clients(args: Args) -> int:
    action = args.action or "list"
    if action == "list":
        data = hotspot.status()
        if args.json:
            print(json.dumps(data["clients"], indent=2))
        else:
            print_clients(data["clients"], data["active"])
        return 0

    client = required(args.client, "the client (MAC, IP or hostname)")
    with lock.command_lock("clients"):
        running = hotspot.current()
        # Only hostapd blocks devices, so with another method running only the saved list changes.
        if (action in ("unblock", "limit", "unlimit") and running is None) or (
            action == "unblock" and running is not None and running.method != "hostapd"
        ):
            return _change_saved(action, client, args.kbps, running)
        st = hotspot.with_running_state("Managing clients")
        target = clients.resolve(clients.list_clients(st), client)

        # Each change is saved in the state before the profile, so a failed profile save
        # can't leave hostapd or tc holding something the state doesn't know about.
        if action == "disconnect":
            clients.disconnect(st, target.mac, block=args.block)
            state_store.save(st)
            if args.block:
                hotspot.remember_block(target.mac, True, st.profile)
            output.ok(f"{'Blocked' if args.block else 'Disconnected'} {target.mac}")
        elif action == "unblock":
            clients.unblock(st, target.mac)
            state_store.save(st)
            hotspot.remember_block(target.mac, False, st.profile)
            output.ok(f"Unblocked {target.mac}")
        elif action == "limit":
            if args.kbps is None:
                raise UsageError("A limit in Kbps is required.")
            kbps = validate.kbps(str(args.kbps))
            clients.set_limit(st, target.mac, kbps)
            state_store.save(st)
            hotspot.remember_limit(target.mac, kbps, st.profile)
            output.ok(f"Limited {target.mac} to {args.kbps} Kbps")
        elif action == "unlimit":
            cleared = clients.clear_limit(st, target.mac)
            state_store.save(st)
            if hotspot.remember_limit(target.mac, None, st.profile) or cleared:
                output.ok(f"Removed the limit for {target.mac}")
            else:
                output.info(f"{target.mac} had no limit.")
        else:
            raise UsageError(f"Unknown clients action: {action}")
        state_store.save(st)
    return 0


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
        if kbps is None:
            raise UsageError("A limit in Kbps is required.")
        hotspot.remember_limit(mac, validate.kbps(str(kbps)), profile)
        output.ok(f"Limited {mac} to {kbps} Kbps from the next start")
    elif hotspot.remember_limit(mac, None, profile):
        output.ok(f"Removed the limit for {mac}")
    else:
        output.info(f"{mac} had no limit.")
    return 0
