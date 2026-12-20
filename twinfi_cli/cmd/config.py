"""config: view and change the active profile's settings."""

from __future__ import annotations

import copy
import getpass
import json
import sys
from typing import Dict, List, Mapping, Optional, Tuple

from .. import units
from ..config import model, store
from ..core import lock, output
from ..core.errors import UsageError
from ..core.output import C
from ..schema import Config, ConfigJson
from ..services import guard, hotspot
from .args import Args

SETTABLE = model.PROFILE_KEYS + ("active_profile",)
# Settings a running hotspot takes on at once (see apply_settings); the rest need a restart.
LIVE_KEYS = {"blocked_macs", "client_limits"}
# Settings the watcher reads as it goes: a restart isn't needed, and would lose the devices' counts.
WATCHED_KEYS = {"idle_stop", "data_cap", "data_cap_period", "client_caps"}


def read_password_stdin() -> str:
    """Read a password without it touching argv, shell history or sudo logs."""
    if sys.stdin.isatty():
        first = getpass.getpass("New hotspot password: ")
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


def display(key: str, value: object) -> Optional[str]:
    """A profile value as text, or None for "not set"."""
    if key in ("hidden", "isolate"):
        return "yes" if value else "no"
    if isinstance(value, list):  # allowed_macs, blocked_macs
        return ", ".join(value) or None
    if key == "client_caps" and isinstance(value, dict):
        return ", ".join(f"{mac}: {units.megabytes(mb) if mb else 'no cap'}" for mac, mb in value.items()) or None
    if isinstance(value, dict):  # client_limits
        return ", ".join(f"{mac}: {kbps} Kbps" for mac, kbps in value.items()) or None
    if key == "idle_stop":
        return f"after {units.duration(value * 60)} with no device" if isinstance(value, int) and value else None
    if key == "data_cap":
        return f"{units.megabytes(value)} per device, then slowed" if isinstance(value, int) and value else None
    if key == "data_cap_period":
        return (
            f"{value} (data_cap {'starts again at midnight' if value == 'daily' else 'lasts until the hotspot stops'})"
        )
    if key == "metered" and value == "auto":
        return "auto (like this computer's connection)"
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
        "idle_stop": "(off: runs until stopped)",
        "data_cap": "(off: no cap)",
    }.get(key, "(auto)")


def apply_settings(settings: Dict[str, Optional[str]], quiet: bool = False) -> Config:
    """Validate everything first, then save once, under the lock."""
    with lock.command_lock("config"):
        config = store.load()
        switched = _save(config, settings)
        applied = [] if switched else _apply_to_running(config, settings)
    if not quiet:
        _report(config, settings, applied)
    return config


def _save(config: Config, settings: Dict[str, Optional[str]]) -> bool:
    """Set ``settings`` (an ``active_profile`` among them switches profile first); True if it switched."""
    switched = "active_profile" in settings
    if switched:
        name = settings.pop("active_profile")
        if not name:
            raise UsageError("active_profile needs a profile name.", hints=["List profiles: twinfi profile list"])
        model.use_profile(config, name)
    for key, value in settings.items():
        model.set_field(config, key, value)
    store.save(config)
    return switched


def _apply_to_running(config: Config, settings: Mapping[str, object]) -> List[str]:
    """Blocks and speed limits work at once; other settings at the next start. What happened, in words."""
    if not LIVE_KEYS & set(settings):
        return []
    other = hotspot.runs_other_profile(config)
    if other is not None:
        return [
            f"The running hotspot uses profile '{other}', so this applies when '{model.active_name(config)}' starts."
        ]
    applied = []
    if "blocked_macs" in settings:
        applied.append(hotspot.apply_blocklist(config["blocked_macs"]))
    if "client_limits" in settings:
        applied.append(hotspot.apply_limits(config["client_limits"]))
    return [message for message in applied if message]


def _report(config: Config, settings: Mapping[str, object], applied: List[str]) -> None:
    for key in settings:
        shown = "(hidden)" if key == "password" else display(key, config.get(key)) or unset_text(key)
        output.ok(f"Set {key} = {shown} for profile '{model.active_name(config)}'")
    for message in applied:
        output.info(message)
    watched = [key for key in ("idle_stop", "data_cap") if config.get(key) and key in settings]
    if "client_caps" in settings and any((config["client_caps"] or {}).values()):
        watched.append("client_caps")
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
        output.hint("Start it again to have it watched: sudo twinfi stop && sudo twinfi start")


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
    generated = store.generate_password() if args.generate_password else None
    if generated is not None:
        settings["password"] = generated
    return settings, generated


def _change(settings: Dict[str, Optional[str]], generated: Optional[str]) -> None:
    hotspot.require_root("Changing the configuration")
    output.head("twinfi — Configuration")
    before = store.load()
    config = apply_settings(settings)
    if generated is not None:
        output.reveal_secret("New password", generated)
    if _needs_restart(before, config) and hotspot.current():
        output.info("Restart the hotspot to apply: sudo twinfi stop && sudo twinfi start")
    output.blank()


def _needs_restart(before: Config, after: Config) -> bool:
    """blocked_macs and client_limits apply at once (apply_settings says so), and the watcher
    follows WATCHED_KEYS; other changes at the next start. Settings saved with their current
    value change nothing."""
    if model.active_name(before) != model.active_name(after):
        return True
    old, new = model.active_profile(before), model.active_profile(after)
    return any(old.get(key) != new.get(key) for key in model.PROFILE_KEYS if key not in LIVE_KEYS | WATCHED_KEYS)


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
