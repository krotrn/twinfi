"""config: view and change the active profile's settings."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Dict, List, Mapping, Optional, Tuple

from ..config import model, store
from ..core import lock, output
from ..core.errors import UsageError
from ..core.output import C
from ..schema import Config, ConfigJson
from ..services import hotspot

SETTABLE = model.PROFILE_KEYS + ("active_profile",)
# Settings a running hotspot takes on at once (see apply_settings); the rest need a restart.
LIVE_KEYS = {"blocked_macs", "client_limits"}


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
    if key == "hidden":
        return "yes" if value else "no"
    if isinstance(value, list):  # allowed_macs, blocked_macs
        return ", ".join(value) or None
    if isinstance(value, dict):  # client_limits
        return ", ".join(f"{mac}: {kbps} Kbps" for mac, kbps in value.items()) or None
    if key in ("band", "channel", "width", "security", "method") and value == "auto":
        return "auto (twinfi picks)"
    return str(value) if value else None


def unset_text(key: str) -> str:
    """What a setting that isn't set means, in words."""
    return {"allowed_macs": "(anyone with the password)", "blocked_macs": "(none)", "client_limits": "(none)"}.get(
        key, "(auto)"
    )


def apply_settings(settings: Dict[str, Optional[str]], quiet: bool = False) -> Config:
    """Validate everything first, then save once, under the lock."""
    with lock.command_lock("config"):
        config = store.load()
        switched = "active_profile" in settings
        if switched:
            name = settings.pop("active_profile")
            if not name:
                raise UsageError("active_profile needs a profile name.", hints=["List profiles: twinfi profile list"])
            model.use_profile(config, name)
        for key, value in settings.items():
            model.set_field(config, key, value)
        store.save(config)
        # Blocks and speed limits work at once; other settings (and a profile switch) at the next start.
        applied: List[Optional[str]] = []
        other = None if switched else hotspot.runs_other_profile(config)
        if other is not None and LIVE_KEYS & set(settings):
            applied.append(
                f"The running hotspot uses profile '{other}', so this applies when "
                f"'{model.active_name(config)}' starts."
            )
        elif not switched:
            if "blocked_macs" in settings:
                applied.append(hotspot.apply_blocklist(config["blocked_macs"]))
            if "client_limits" in settings:
                applied.append(hotspot.apply_limits(config["client_limits"]))
    if not quiet:
        for key in settings:
            shown = "(hidden)" if key == "password" else display(key, config.get(key)) or unset_text(key)
            output.ok(f"Set {key} = {shown} for profile '{model.active_name(config)}'")
        for message in applied:
            if message:
                output.info(message)
    return config


def show_profile(name: str, values: Mapping[str, object], reveal: bool) -> None:
    output.info(f"Profile: {C.BOLD}{name}{C.RESET}")
    for key in model.PROFILE_KEYS:
        value = values.get(key)
        if key == "password":
            if value is None:
                shown = f"{C.DIM}(not set or not readable — use sudo){C.RESET}"
            else:
                shown = str(value) if reveal else f"{C.DIM}(hidden — --show-password){C.RESET}"
        elif display(key, value):
            shown = f"{C.YELLOW}{display(key, value)}{C.RESET}"
        else:
            shown = f"{C.DIM}{unset_text(key)}{C.RESET}"
        output.detail(f"{key:<13} {shown}")


def cmd_config(args: argparse.Namespace) -> int:
    settings: Dict[str, Optional[str]] = {}
    for item in args.set or []:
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

    if settings:
        hotspot.require_root("Changing the configuration")
        output.head("twinfi — Configuration")
        before = store.load()
        config = apply_settings(settings)
        # blocked_macs and client_limits are applied at once (apply_settings says so); other
        # changes at the next start. Settings saved with their current value change nothing.
        needs_restart = model.active_name(before) != model.active_name(config) or any(
            model.active_profile(before).get(key) != model.active_profile(config).get(key)
            for key in model.PROFILE_KEYS
            if key not in LIVE_KEYS
        )
        if generated is not None:
            output.reveal_secret("New password", generated)
        if needs_restart and hotspot.current():
            output.info("Restart the hotspot to apply: sudo twinfi stop && sudo twinfi start")
        output.blank()
        return 0

    if args.show_password:
        hotspot.require_root("Showing the password")
    config = store.load()
    if getattr(args, "json", False):
        profile = model.active_profile(config)
        data: ConfigJson = {
            "active_profile": model.active_name(config),
            "profiles": model.profile_names(config),
            "settings": {
                "ssid": profile["ssid"],
                "band": profile["band"],
                "channel": profile["channel"],
                "width": profile["width"],
                "security": profile["security"],
                "method": profile["method"],
                "interface": profile["interface"],
                "hidden": profile["hidden"],
                "allowed_macs": profile["allowed_macs"],
                "blocked_macs": profile["blocked_macs"],
                "client_limits": profile["client_limits"],
            },
        }
        if args.show_password:
            data["password"] = config["password"]
            # What phones join right now, which differs from the profile until a restart.
            data["join"] = hotspot.join_details(config)
        print(json.dumps(data, indent=2))
        return 0
    output.head("twinfi — Configuration")
    output.blank()
    output.info(f"Profiles: {', '.join(model.profile_names(config))}")
    show_profile(model.active_name(config), model.active_profile(config), args.show_password)
    output.blank()
    output.info("Change with: sudo twinfi config --set ssid=MyHotspot   |   sudo twinfi config --password-stdin")
    output.blank()
    return 0
