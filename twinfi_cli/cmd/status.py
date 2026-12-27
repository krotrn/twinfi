"""status: read-only view of the hotspot (mutating flags are deprecated aliases)."""

from __future__ import annotations

import json
import sys
from typing import Optional, Sequence, TextIO

from .. import units
from ..config import validate
from ..core import output
from ..core.errors import TwinfiError, UsageError
from ..core.output import C
from ..schema import InterfaceJson, Status, VpnJson
from ..services import hotspot
from .args import Args

EXIT_INACTIVE = 3


def cmd_status(args: Args) -> int:
    deprecated = _forward_deprecated(args)
    if deprecated is not None:
        return deprecated

    if args.check:
        return 0 if hotspot.current() else EXIT_INACTIVE

    if args.serve:
        return _serve()

    data = hotspot.status()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    if args.clients:
        from .clients import print_clients

        print_clients(data["clients"], data["active"])
        return 0

    output.head("twinfi — Status")
    output.blank()
    _show_hotspot(data)
    if data["settings_lost"]:
        output.warn("The hotspot doesn't start by itself: its settings are damaged or gone.")
        output.detail("Put them back: sudo twinfi restore FILE")
        if not data["active"]:
            output.detail("Or start it with what is left: sudo twinfi start")
    output.blank()
    _show_interfaces(data["interfaces"])
    output.blank()
    cfg = data["config"]
    output.info(f"Profile: {cfg['active_profile']}  (SSID {cfg['ssid']})")
    output.blank()
    return 0


def _serve() -> int:
    """Until the input ends. Starting twinfi takes many times longer than reading the status."""
    asked: TextIO = sys.stdin
    while asked.readline():
        try:
            answer = json.dumps(hotspot.status())
        except (TwinfiError, OSError) as exc:
            output.warn(str(exc))
            answer = "null"
        print(answer, flush=True)
    return 0


def _show_hotspot(data: Status) -> None:
    hs = data["hotspot"]
    if not hs:
        output.info("Hotspot is not running.")
        if data["stale"]:
            output.warn("A previous hotspot stopped unexpectedly; the next start cleans it up.")
        return
    band = validate.band_name(hs["band"])
    output.ok(
        f"Hotspot {C.BOLD}{hs['ssid']}{C.RESET} active on {hs['ap_interface']} "
        f"({hs['method']}, channel {hs['channel']}, {band})"
    )
    if hs.get("subnet"):
        output.detail(f"Subnet {hs['subnet']}, gateway {hs['gateway']}")
    if hs["guest"]:
        output.detail(f"Guest network {hs['guest']['ssid']}, {hs['guest']['subnet']}")
    if data["vpn"]:
        output.detail(_vpn_text(data["vpn"]))
    v6 = hs["ipv6"]
    if "prefix" in v6:
        output.detail(f"IPv6 {v6['prefix']}, gateway {v6.get('gateway')}")
    used = units.data_size(data["data_used_bytes"])
    output.detail(f"Clients connected: {len(data['clients'])}" + (f" · {used} used since the start" if used else ""))
    if data["total_cap_bytes"]:
        cap_used = units.data_size(data["total_cap_used_bytes"]) or "not counted"
        # The settings in the status are the active profile's; another may run.
        known = hs["profile"] in (None, data["config"]["active_profile"])
        today = " today" if known and data["config"]["data_cap_period"] == "daily" else ""
        output.detail(f"Total data cap: {cap_used} of {units.data_size(data['total_cap_bytes'])} used{today}")
    stops = units.clock(data["idle_stop_at"])
    if stops:
        output.detail(f"Stops at {stops} unless a device connects (idle_stop)")
    _show_notes(hs["notes"])


def _show_notes(notes: Sequence[str]) -> None:
    if notes:
        output.blank()
        output.info("Why it runs this way:")
        for note in notes:
            output.detail(note)


def _vpn_text(vpn: VpnJson) -> str:
    who = "every device" if vpn["devices"] is None else f"{len(vpn['devices'])} chosen"
    if vpn["state"] == "not_applied":
        return f"VPN isn't applied: devices may go past it ({who})"
    return f"VPN {vpn['interface']} ({who})" if vpn["interface"] else f"VPN down: no internet ({who})"


def _show_interfaces(ifaces: Sequence[InterfaceJson]) -> None:
    output.info("WiFi interfaces:")
    for iface in ifaces:
        if iface["connected_ssid"]:
            link = f"→ {C.GREEN}{iface['connected_ssid']}{C.RESET}"
        else:
            link = f"{C.DIM}{iface['type']}{C.RESET}"
        output.detail(f"{C.BOLD}{iface['name']}{C.RESET}  {link}")


def _forward_deprecated(args: Args) -> Optional[int]:
    """Old ``status --disconnect/--limit-client/--use-profile`` flags still work, with a warning."""
    if args.use_profile:
        from .profile import cmd_profile

        output.warn("'status --use-profile' is deprecated; use 'twinfi profile use NAME'.")
        return cmd_profile(Args(command="profile", action="use", name=args.use_profile))
    if not args.disconnect and not args.limit_client and args.limit_kbps is None:
        return None
    from .clients import cmd_clients  # not for every `twinfi status`: the app runs it all the time

    if args.disconnect:
        output.warn("'status --disconnect' is deprecated; use 'twinfi clients disconnect CLIENT'.")
        return cmd_clients(Args(command="clients", action="disconnect", client=args.disconnect))
    output.warn("'status --limit-client' is deprecated; use 'twinfi clients limit CLIENT KBPS'.")
    if not args.limit_client or args.limit_kbps is None:
        raise UsageError("--limit-client and --limit-kbps must be used together.")
    return cmd_clients(Args(command="clients", action="limit", client=args.limit_client, kbps=args.limit_kbps))
