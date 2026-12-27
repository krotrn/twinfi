"""config: view and change the active profile's settings."""

from __future__ import annotations

import copy
import getpass
import json
import sys
from datetime import datetime, timezone
from typing import Callable, Dict, List, Mapping, Optional, Set, Tuple

from .. import units
from ..config import model, sites, store, validate
from ..core import output
from ..core.errors import TwinfiError, UsageError
from ..core.output import C
from ..schema import Config, ConfigJson, Settings
from ..services import guard, hotspot
from .args import Args

# The others have commands of their own: twinfi people, guest and groups.
OWN_COMMANDS = ("people", "guest_ssid", "device_groups")
SETTABLE = tuple(key for key in model.PROFILE_KEYS if key not in OWN_COMMANDS) + ("active_profile",)
# Settings a running hotspot takes on at once (see apply_settings); the rest need a restart.
ADDRESS_KEYS = {"client_addresses", "port_forwards"}
RULE_KEYS = ADDRESS_KEYS | {"block_ads", "blocked_sites", "client_blocked_sites"}  # DHCP, DNS and ports
PAUSE_KEYS = {"paused_macs", "client_downtime", "client_screen_time"}  # who has no internet now
VPN_KEYS = {"vpn", "vpn_devices"}
LIVE_KEYS = {"blocked_macs", "client_limits", "guest_passes"} | PAUSE_KEYS | RULE_KEYS | VPN_KEYS
# Settings the watcher reads as it goes: a restart isn't needed, and would lose the devices' counts.
WATCHED_KEYS = {"idle_stop", "data_cap", "data_cap_period", "total_cap", "total_cap_action", "client_caps"}


def read_password_stdin(prompt: str = "New hotspot password: ") -> str:
    """Read a password without it touching argv, shell history or sudo logs."""
    if sys.stdin.isatty():
        first = getpass.getpass(prompt)
        if getpass.getpass("Repeat password: ") != first:
            raise UsageError("Passwords do not match.")
        return first
    return sys.stdin.readline().rstrip("\r\n")


def parse_assignment(text: str) -> Tuple[str, str]:
    key, sep, value = text.partition("=")
    key = key.strip()
    if not sep:
        raise UsageError(f"Expected KEY=VALUE, got '{text}'.")
    if key not in SETTABLE:
        raise UsageError(f"Unknown config key: {key}", hints=[f"Valid keys: {', '.join(SETTABLE)}"])
    return key, value


def _per_device(value: object, show: Callable[[object], str]) -> Optional[str]:
    """``{mac: x}`` as "mac: x, ..." with ``show(x)``; None when empty or not a mapping."""
    if not isinstance(value, dict):
        return None
    return ", ".join(f"{mac}: {show(x)}" for mac, x in value.items()) or None


def _count(value: object, show: Callable[[int], str]) -> Optional[str]:
    """A number of minutes or MB with ``show``; None when off."""
    return show(value) if isinstance(value, int) and value else None


def screen_time_text(minutes: object) -> str:
    return units.duration(minutes * 60) if isinstance(minutes, int) else ""


def _site_titles(value: object) -> Optional[str]:
    return ", ".join(sites.title(str(site)) for site in value) or None if isinstance(value, list) else None


# How the settings that need more than their value read, in words; None for "not set".
_DISPLAY: Dict[str, Callable[[object], Optional[str]]] = {
    "hidden": lambda v: "yes" if v else "no",
    "isolate": lambda v: "yes" if v else "no",
    "ipv6": lambda v: "yes" if v else "no",
    "client_limits": lambda v: _per_device(v, lambda kbps: f"{kbps} Kbps"),
    "client_caps": lambda v: _per_device(v, lambda mb: units.megabytes(mb) if isinstance(mb, int) and mb else "no cap"),
    "client_downtime": lambda v: _per_device(v, lambda when: f"no internet {when}"),
    "client_screen_time": lambda v: _per_device(v, lambda m: f"{screen_time_text(m)} a day"),
    "client_addresses": lambda v: _per_device(v, lambda number: f"address ending in .{number}"),
    "port_forwards": lambda v: _per_device(v, lambda inside: f"to {str(inside).replace('/', ' port ')}"),
    "block_ads": lambda v: "yes" if v else "no",
    "blocked_sites": _site_titles,
    "client_blocked_sites": lambda v: _per_device(v, lambda chosen: (_site_titles(chosen) or "").replace(", ", " + ")),
    "device_groups": lambda v: ", ".join(map(str, v)) or None if isinstance(v, dict) else None,
    "guest_passes": lambda v: _per_device(v, lambda when: f"until {units.moment(str(when))}"),
    "idle_stop": lambda v: _count(v, lambda m: f"after {units.duration(m * 60)} with no device"),
    "data_cap": lambda v: _count(v, lambda mb: f"{units.megabytes(mb)} per device, then slowed"),
    "total_cap": lambda v: _count(v, lambda mb: f"{units.megabytes(mb)} for all devices together"),
    "total_cap_action": lambda v: (
        f"{v} (past total_cap {'the hotspot stops' if v == 'stop' else 'every device is slowed'})"
    ),
    "data_cap_period": lambda v: (
        f"{v} (data_cap {'starts again at midnight' if v == 'daily' else 'lasts until the hotspot stops'})"
    ),
}


def display(key: str, value: object) -> Optional[str]:
    """A profile value as text, or None for "not set"."""
    shown = _DISPLAY.get(key)
    if shown is not None:
        return shown(value)
    if isinstance(value, list):  # allowed_macs, blocked_macs
        return ", ".join(value) or None
    if key == "metered" and value == "auto":
        return "auto (like this computer's connection)"
    if key == "vpn" and value == "auto":
        return "auto (the VPN that is up)"
    if key in ("band", "channel", "width", "security", "method") and value == "auto":
        return "auto (twinfi picks)"
    return str(value) if value else None


def unset_text(key: str) -> str:
    """What a setting that isn't set means, in words."""
    return {
        "allowed_macs": "(anyone with the password)",
        "blocked_macs": "(none)",
        "client_limits": "(none)",
        "client_caps": "(none)",
        "paused_macs": "(none)",
        "client_downtime": "(none)",
        "client_screen_time": "(none)",
        "client_addresses": "(none)",
        "port_forwards": "(none)",
        "blocked_sites": "(none)",
        "client_blocked_sites": "(none)",
        "device_groups": "(none)",
        "guest_passes": "(none)",
        "people": "(everyone uses the password)",
        "guest_ssid": "(no guest network)",
        "vpn": "(off: devices use this computer's connection)",
        "vpn_devices": "(all, with vpn on)",
        "idle_stop": "(off: runs until stopped)",
        "data_cap": "(off: no cap)",
        "total_cap": "(off: no cap)",
    }.get(key, "(auto)")


def apply_settings(settings: Dict[str, Optional[str]], quiet: bool = False) -> None:
    """Validate everything first, then save once, under the lock. ``quiet``: for a start, which
    leaves the network of a hotspot that already runs alone."""
    network: Optional[str] = None
    vpn = validate.vpn(settings.get("vpn"))
    if vpn not in (None, "auto"):
        hotspot.require_vpn(str(vpn))
    with hotspot.changing("config"):
        config = store.load()
        before = model.normalize(config)
        switched = _save(config, settings)
        waits = _waiting(before, config)
        if not quiet and not waits - hotspot.NETWORK_KEYS:  # empty after a switch of profile
            network = _apply_network(config, waits)
        try:
            applied = [] if switched else _apply_to_running(config, settings, before)
        except TwinfiError:
            if not quiet:
                _report_network(waits, network)
            raise
    if not quiet:
        _report(config, settings, applied)
        _report_network(waits, network)


def _report_network(waits: Set[str], applied: Optional[str]) -> None:
    if applied:
        output.info(applied)
    elif waits and hotspot.current():
        output.info("Restart the hotspot to apply: sudo twinfi restart")


def _apply_network(config: Config, keys: Set[str]) -> Optional[str]:
    """Change the network of the running hotspot, if it runs this profile; None if that takes a restart."""
    return hotspot.apply_network(keys) if keys and hotspot.runs_other_profile(config) is None else None


def _save(config: Config, settings: Dict[str, Optional[str]]) -> bool:
    """Set ``settings`` (an ``active_profile`` among them switches profile first); True if it switched."""
    switched = "active_profile" in settings
    if switched:
        name = settings.pop("active_profile")
        if not name:
            raise UsageError("active_profile needs a profile name.", hints=["List profiles: twinfi profile list"])
        model.use_profile(config, name)
    if settings.get("password") in store.load_people(model.active_name(config)).values():
        raise UsageError("Someone has that password as their own (twinfi people): choose another.")
    if settings.get("password") and hotspot.guest_has_password(config, settings["password"]):
        raise UsageError("The guest network has that password: guests could join this one. Choose another.")
    if config["guest_ssid"] and settings.get("ssid") == config["guest_ssid"]:
        raise UsageError("The guest network has that name (twinfi guest): choose another.")
    passes = dict(config["guest_passes"] or {})
    for key, value in settings.items():
        model.set_field(config, key, value)
    if ADDRESS_KEYS & set(settings):
        model.use_addresses(config)
    for mac in _new_passes(passes, config["guest_passes"] or {}):
        model.set_blocked(config, mac, False)  # a guest may join until its pass ends
    store.save(config)
    return switched


def _new_passes(before: Mapping[str, str], after: Mapping[str, str]) -> List[str]:
    """The devices given a pass, or a new end to theirs, that hasn't ended: they are guests now.
    The others keep what they have, such as a block made before their pass ends."""
    now = datetime.now(timezone.utc)
    return [mac for mac, when in after.items() if before.get(mac) != when and datetime.fromisoformat(when) > now]


def _apply_to_running(config: Config, settings: Mapping[str, object], before: Settings) -> List[str]:
    """Blocks and speed limits work at once; other settings at the next start. What happened, in words."""
    if not LIVE_KEYS & set(settings):
        return []
    other = hotspot.runs_other_profile(config)
    if other is not None:
        return [
            f"The running hotspot uses profile '{other}', so this applies when '{model.active_name(config)}' starts."
        ]
    applied = []
    if "blocked_macs" in settings or "guest_passes" in settings:
        applied.append(hotspot.apply_blocklist(config["blocked_macs"]))
    if "client_limits" in settings:
        applied.append(hotspot.apply_limits(config["client_limits"]))
    if PAUSE_KEYS & set(settings):
        applied.append(hotspot.apply_paused())
    if RULE_KEYS & set(settings):
        applied.append(hotspot.apply_device_rules())
    if VPN_KEYS & set(settings):
        problem = hotspot.apply_saved_vpn(before, model.active_name(config))
        applied.append("Applied to the running hotspot." if problem == "" else problem)
    return [message for message in applied if message]


def _report(config: Config, settings: Mapping[str, object], applied: List[str]) -> None:
    for key in settings:
        shown = "(hidden)" if key == "password" else display(key, config.get(key)) or unset_text(key)
        output.ok(f"Set {key} = {shown} for profile '{model.active_name(config)}'")
    for message in applied:
        output.info(message)
    watched = [key for key in ("idle_stop", "data_cap", "total_cap") if config.get(key) and key in settings]
    if "client_caps" in settings and any((config["client_caps"] or {}).values()):
        watched.append("client_caps")
    per_device = ("guest_passes", "client_downtime", "client_screen_time")
    watched += [key for key in per_device if key in settings and config.get(key)]
    warn_unwatched(watched)


def warn_unwatched(watched: List[str]) -> None:
    """Say when settings only the watcher follows (``watched``, just set) won't be followed."""
    if not watched:
        return
    them = " or ".join(watched)
    if not guard.available():
        # Only systemd gets a watcher with `twinfi start` and the app (services/guard.py).
        output.warn("On this system only the service (sudo twinfi enable) and sudo twinfi run watch the hotspot.")
        output.hint(f"A hotspot started with twinfi start or the app won't follow {them}.")
    elif hotspot.current() is not None and not guard.active() and not guard.service_watches():
        output.warn(f"No watcher runs for the hotspot, so it won't follow {them} unless sudo twinfi run started it.")
        output.hint("Start it again to have it watched: sudo twinfi restart")


def show_profile(name: str, values: Mapping[str, object], reveal: bool) -> None:
    output.info(f"Profile: {C.BOLD}{name}{C.RESET}")
    for key in model.PROFILE_KEYS:
        value = values.get(key)
        if key == "password":
            if value is None:
                shown = f"{C.DIM}(not set or not readable — use sudo){C.RESET}"
            elif reveal:
                output.reveal_field(f"{key:<13} {value}")
                continue
            else:
                shown = f"{C.DIM}(hidden — --show-password){C.RESET}"
        elif display(key, value):
            shown = f"{C.YELLOW}{display(key, value)}{C.RESET}"
        else:
            shown = f"{C.DIM}{unset_text(key)}{C.RESET}"
        output.detail(f"{key:<13} {shown}")


def cmd_config(args: Args) -> int:
    settings, generated = _requested(args)
    if settings:
        _change(settings, generated)
    else:
        _show(args.json, args.show_password)
    return 0


def _requested(args: Args) -> Tuple[Dict[str, Optional[str]], Optional[str]]:
    """The settings the command line asks to change, and a generated password, if one was asked for."""
    settings: Dict[str, Optional[str]] = {}
    for item in args.assignments or []:
        key, value = parse_assignment(item)
        if key == "password":
            output.warn("Passwords given on the command line end up in shell history and sudo logs.")
            output.detail("Prefer: sudo twinfi config --password-stdin")
        settings[key] = value
    if args.password_stdin:
        settings["password"] = read_password_stdin()
    generated = validate.generate_password() if args.generate_password else None
    if generated is not None:
        settings["password"] = generated
    return settings, generated


def _change(settings: Dict[str, Optional[str]], generated: Optional[str]) -> None:
    hotspot.require_root("Changing the configuration")
    output.head("twinfi — Configuration")
    apply_settings(settings)
    if generated is not None:
        output.reveal_secret("New password", generated)
    output.blank()


def _waiting(before: Config, after: Config) -> Set[str]:
    """The settings that changed and aren't taken on as they are saved: LIVE_KEYS apply at once
    (apply_settings says so), and the watcher follows WATCHED_KEYS. Settings saved with their
    current value change nothing."""
    if model.active_name(before) != model.active_name(after):
        return {"active_profile"}
    old, new = model.active_profile(before), model.active_profile(after)
    return {key for key in model.PROFILE_KEYS if key not in LIVE_KEYS | WATCHED_KEYS and old.get(key) != new.get(key)}


def _show(as_json: bool, reveal: bool) -> None:
    if reveal:
        hotspot.require_root("Showing the password")
    config = store.load()
    if as_json:
        if reveal:
            output.reveal_document(json.dumps(with_secrets(config_json(config), config), indent=2))
        else:
            print(json.dumps(config_json(config), indent=2))
        return
    output.head("twinfi — Configuration")
    output.blank()
    output.info(f"Profiles: {', '.join(model.profile_names(config))}")
    show_profile(model.active_name(config), model.active_profile(config), reveal)
    output.blank()
    output.info("Change with: sudo twinfi config --set ssid=MyHotspot   |   sudo twinfi config --password-stdin")
    output.blank()


def config_json(config: Config) -> ConfigJson:
    """``config --json``: the active profile's settings. Never a secret: see :func:`with_secrets`."""
    return {
        "active_profile": model.active_name(config),
        "profiles": model.profile_names(config),
        "settings": model.settings_of(model.active_profile(config)),
    }


def with_secrets(document: ConfigJson, config: Config) -> ConfigJson:
    """``config --json --show-password``: ``document`` with the password and what phones join.

    A new document, so the public one stays free of secrets; only
    :func:`twinfi_cli.core.output.reveal_document` may print it.
    """
    revealed = copy.copy(document)
    revealed["password"] = config["password"]
    # What phones join right now, which differs from the profile until a restart.
    revealed["join"] = hotspot.join_details(config)
    return revealed
