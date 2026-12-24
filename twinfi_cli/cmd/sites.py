"""sites: block sites and ads, for every device or one."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from ..config import model, sites, store
from ..core import lock, output
from ..core.errors import UsageError
from ..net import adlist
from ..services import hotspot
from .args import Args
from .clients import mac_of


def cmd_sites(args: Args) -> int:
    if args.action == "block":
        return _block([sites.site(each) for each in args.sites or []], args.device)
    if args.action == "unblock":
        return _unblock(args.sites or [], args.device)
    if args.action == "ads":
        return _ads(args.switch)
    return _list()


def _list() -> int:
    running = hotspot.current()
    settings = model.profile_or_active(store.load(), running.profile if running else None)
    output.detail(f"Ads       {_ads_text(settings['block_ads'])}")
    everyone, devices = settings["blocked_sites"] or [], settings["client_blocked_sites"] or {}
    if everyone:
        output.detail(f"Everyone  {', '.join(map(sites.title, everyone))}")
    for mac, chosen in devices.items():
        output.detail(f"{mac}  {', '.join(map(sites.title, chosen))}")
    if not everyone and not devices:
        output.info("No sites are blocked. Block one with: sudo twinfi sites block SITE [--device DEVICE]")
        output.info(f"SITE is a name such as example.com, or one of: {', '.join(sites.SERVICES)}")
    return 0


def _ads_text(on: bool) -> str:
    found = adlist.info()
    if not on:
        return "not blocked"
    if found is None:
        return "not blocked: the list isn't downloaded yet (sudo twinfi sites ads on)"
    day = datetime.fromisoformat(found["updated_at"]).astimezone().strftime("%Y-%m-%d")
    return f"blocked ({found['names']} sites; list of {day})"


def _block(chosen: List[str], device: Optional[str]) -> int:
    hotspot.require_root("Blocking sites")
    with lock.command_lock("sites"):
        running = hotspot.current()
        mac = mac_of(device) if device is not None else None
        for site in chosen:
            hotspot.remember_site(site, True, mac, running.profile if running else None)
        message = hotspot.apply_device_rules()  # though nothing changed: it may have failed the last time
    for site in chosen:
        output.ok(f"{sites.title(site)} is blocked" + (f" for {mac}" if mac else ""))
    if message:
        output.info(message)
    output.hint("A device may remember a site's address for some minutes.")
    return 0


def _unblock(said: List[str], device: Optional[str]) -> int:
    """Stop blocking the sites ``said``, or "all" of them."""
    everything = said == ["all"]
    chosen = [] if everything else [sites.site(each) for each in said]
    hotspot.require_root("Blocking sites")
    with lock.command_lock("sites"):
        running = hotspot.current()
        profile = running.profile if running else None
        mac = mac_of(device) if device is not None else None
        if everything:
            settings = model.profile_or_active(store.load(), profile)
            of_device = (settings["client_blocked_sites"] or {}).get(mac or "")
            chosen = list((of_device if mac else settings["blocked_sites"]) or [])
        changed = [site for site in chosen if hotspot.remember_site(site, False, mac, profile)]
        message = hotspot.apply_device_rules()  # as in _block
    whom = f" for {mac}" if mac else ""
    for site in chosen:
        if site in changed:
            output.ok(f"{sites.title(site)} isn't blocked{whom} any more")
        else:
            output.info(f"{sites.title(site)} wasn't blocked{whom}.")
    if message:
        output.info(message)
    return 0


def _ads(switch: Optional[str]) -> int:
    """Block ads ("on"), stop that ("off") or download the list again ("update")."""
    if switch is None:
        running = hotspot.current()
        settings = model.profile_or_active(store.load(), running.profile if running else None)
        output.detail(f"Ads       {_ads_text(settings['block_ads'])}")
        return 0
    if switch not in ("on", "off", "update"):
        raise UsageError(f"Expected on, off or update, got {switch!r}.")
    hotspot.require_root("Blocking ads")
    if switch == "update" or (switch == "on" and adlist.info() is None):
        output.info("Downloading the ad list…")
        count = adlist.update()  # without the lock: it can take a while
        output.ok(f"The ad list has {count} sites")
    with lock.command_lock("sites"):
        running = hotspot.current()
        if switch != "update":
            hotspot.remember_block_ads(switch == "on", running.profile if running else None)
        message = hotspot.apply_device_rules()
    if switch != "update":
        output.ok("Ads are blocked" if switch == "on" else "Ads aren't blocked any more")
    if message:
        output.info(message)
    return 0
