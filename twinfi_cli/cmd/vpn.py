"""vpn: send devices through a VPN of this computer, or cut their internet while it is down.

Adding one from a file and connecting it is in .vpnfile."""

from __future__ import annotations

import json
from typing import List, Optional

from ..config import model, store, validate
from ..core import output
from ..core.errors import UsageError
from ..schema import Settings, VpnJson, VpnStatus
from ..services import hotspot
from . import vpnfile
from .args import Args
from .clients import mac_of

AUTO = "auto"


def cmd_vpn(args: Args) -> int:
    if args.action == "on":
        return _on(args.interface, args.only, args.all_devices)
    if args.action == "off":
        return _off()
    if args.action == "import":
        return vpnfile.import_file(args)
    if args.action == "connect":
        return vpnfile.connect(args.vpn, args.log)
    if args.action == "disconnect":
        return vpnfile.disconnect(args.vpn)
    if args.action == "delete":
        return vpnfile.delete(args.vpn)
    if args.action == "add":
        return _add(args.client or "")
    if args.action == "remove":
        return _remove(args.client or "")
    return _list(args.json)


def _running_profile() -> Optional[str]:
    running = hotspot.current()
    return running.profile if running is not None else None


def _settings() -> Settings:
    return model.profile_or_active(store.load(), _running_profile())


def _list(as_json: bool) -> int:
    found: VpnStatus = {"vpn": hotspot.vpn_info(store.load(), hotspot.current()), "vpns": hotspot.available_vpns()}
    if as_json:
        print(json.dumps(found, indent=2))
        return 0
    info = found["vpn"]
    if info is None:
        output.info("Devices don't go through a VPN. Send them through one: sudo twinfi vpn on")
    else:
        output.info(_sentence(info))
        for mac in info["devices"] or []:
            output.detail(mac)
        _tell(info)
    if found["vpns"]:
        shown = ", ".join(vpn["name"] + ("" if vpn["up"] else " (down)") for vpn in found["vpns"])
        output.info(f"VPNs of this computer: {shown}")
    else:
        output.info("This computer has no VPN up. Connect one with its own program, or add one from its file:")
        output.detail("sudo twinfi vpn import FILE.ovpn (or WireGuard's .conf)")
    return 0


def _sentence(info: VpnJson) -> str:
    vpn = "the VPN that is up" if info["setting"] == AUTO else f"the VPN {info['setting']}"
    if info["state"] == "not_applied":
        return f"{'Every device' if info['devices'] is None else 'These devices'} should go through {vpn}"
    if info["devices"] is None:
        return f"Every device goes through {vpn}, or has no internet"
    return f"These devices go through {vpn}, or have no internet"


def _tell(info: VpnJson) -> None:
    """How the VPN does now."""
    if info["state"] == "waiting":
        output.info("That applies when the hotspot runs." + (f" {info['problem']}" if info["problem"] else ""))
    elif info["state"] == "not_applied":
        output.warn(info["problem"] or "It isn't applied.")
    elif info["interface"] is None:
        output.warn(f"They have no internet now. {info['problem'] or ''}".rstrip())
    else:
        output.ok(f"They use {info['interface']} now, and its DNS: {', '.join(info['dns'])}")
        if info["problem"]:
            output.warn(info["problem"])
        if info["hint"]:
            output.hint(info["hint"])


def _on(interface: Optional[str], only: Optional[List[str]], everyone: bool) -> int:
    hotspot.require_root("Sending devices through a VPN")
    if only and everyone:
        raise UsageError("--only and --all exclude each other.")
    wanted = validate.vpn(interface) if interface is not None else None
    if interface is not None and wanted is None:
        return _off()
    with hotspot.changing("vpn"):
        settings = _settings()
        setting = wanted or settings["vpn"] or AUTO
        # Turned on, it is for every device; while it is on, those chosen stay, and are said below.
        kept = settings["vpn_devices"] if settings["vpn"] is not None and not everyone else None
        chosen = [mac_of(device) for device in only] if only else kept
        hotspot.choose_vpn(setting, chosen, _running_profile())
        info = hotspot.vpn_info(store.load(), hotspot.current())
    if info is not None:
        output.ok(_sentence(info))
        for mac in chosen or []:
            output.detail(mac)
        _tell(info)
    return 0


def _off() -> int:
    hotspot.require_root("Sending devices through a VPN")
    with hotspot.changing("vpn"):
        was_on = _settings()["vpn"] is not None
        message = hotspot.choose_vpn(None, None, _running_profile())  # though off: something may be left of it
    if was_on:
        output.ok("Devices don't go through the VPN any more: they use this computer's own connection")
    else:
        output.info("Devices don't go through a VPN.")
    if message:
        output.warn(message)
    return 0


def _add(device: str) -> int:
    hotspot.require_root("Sending devices through a VPN")
    with hotspot.changing("vpn"):
        settings, mac = _settings(), mac_of(device)
        on, devices = settings["vpn"] is not None, settings["vpn_devices"]
        if on and devices is None:
            output.info("Every device goes through the VPN already. To have only some do: twinfi vpn on --only DEVICE")
            return 0
        chosen = [*(devices or []), mac] if on else [mac]
        hotspot.choose_vpn(settings["vpn"] or AUTO, chosen, _running_profile())
        info = hotspot.vpn_info(store.load(), hotspot.current())
    output.ok(f"{mac} goes through the VPN, or has no internet")
    if info is not None:
        _tell(info)
    output.hint("A device that changes its Wi-Fi (MAC) address goes past it: turn private addresses off on it.")
    return 0


def _remove(device: str) -> int:
    hotspot.require_root("Sending devices through a VPN")
    with hotspot.changing("vpn"):
        settings, mac = _settings(), mac_of(device)
        devices = settings["vpn_devices"]
        if settings["vpn"] is None or (devices is not None and mac not in devices):
            output.info(f"{mac} doesn't go through the VPN.")
            return 0
        if devices is None:
            raise UsageError(
                "Every device goes through the VPN.",
                hints=["Name those that should, and no others do: sudo twinfi vpn on --only DEVICE..."],
            )
        left = [each for each in devices if each != mac]
        message = hotspot.choose_vpn(settings["vpn"] if left else None, left or None, _running_profile())
    output.ok(f"{mac} doesn't go through the VPN any more")
    if not left:
        output.info("It was the last one, so the VPN is off for the hotspot.")
    elif message:
        output.warn(message)
    return 0
