"""status: read-only view of the hotspot (mutating flags are deprecated aliases)."""

from __future__ import annotations

import json
from typing import Optional

from ..core import output
from ..core.errors import UsageError
from ..core.output import C
from ..services import hotspot
from .args import Args

EXIT_INACTIVE = 3


def cmd_status(args: Args) -> int:
    deprecated = _forward_deprecated(args)
    if deprecated is not None:
        return deprecated

    if args.check:
        return 0 if hotspot.current() else EXIT_INACTIVE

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
    hs = data["hotspot"]
    if hs:
        band = "5 GHz" if hs["band"] == "a" else "2.4 GHz"
        output.ok(
            f"Hotspot {C.BOLD}{hs['ssid']}{C.RESET} active on {hs['ap_interface']} "
            f"({hs['method']}, channel {hs['channel']}, {band})"
        )
        if hs.get("subnet"):
            output.detail(f"Subnet {hs['subnet']}, gateway {hs['gateway']}")
        output.detail(f"Clients connected: {len(data['clients'])}")
        if hs.get("notes"):
            output.blank()
            output.info("Why it runs this way:")
            for note in hs["notes"]:
                output.detail(note)
    else:
        output.info("Hotspot is not running.")
        if data["stale"]:
            output.warn("A previous hotspot stopped unexpectedly; the next start cleans it up.")

    output.blank()
    output.info("WiFi interfaces:")
    for iface in data["interfaces"]:
        if iface["connected_ssid"]:
            link = f"→ {C.GREEN}{iface['connected_ssid']}{C.RESET}"
        else:
            link = f"{C.DIM}{iface['type']}{C.RESET}"
        output.detail(f"{C.BOLD}{iface['name']}{C.RESET}  {link}")
    output.blank()
    cfg = data["config"]
    output.info(f"Profile: {cfg['active_profile']}  (SSID {cfg['ssid']})")
    output.blank()
    return 0


def _forward_deprecated(args: Args) -> Optional[int]:
    """Old ``status --disconnect/--limit-client/--use-profile`` flags still work, with a warning."""
    from .clients import cmd_clients
    from .profile import cmd_profile

    if args.use_profile:
        output.warn("'status --use-profile' is deprecated; use 'twinfi profile use NAME'.")
        return cmd_profile(Args(command="profile", action="use", name=args.use_profile))
    if args.disconnect:
        output.warn("'status --disconnect' is deprecated; use 'twinfi clients disconnect CLIENT'.")
        return cmd_clients(Args(command="clients", action="disconnect", client=args.disconnect))
    if args.limit_client or args.limit_kbps is not None:
        output.warn("'status --limit-client' is deprecated; use 'twinfi clients limit CLIENT KBPS'.")
        if not args.limit_client or args.limit_kbps is None:
            raise UsageError("--limit-client and --limit-kbps must be used together.")
        return cmd_clients(Args(command="clients", action="limit", client=args.limit_client, kbps=args.limit_kbps))
    return None
