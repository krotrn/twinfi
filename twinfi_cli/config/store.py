"""Loading and saving configuration.

* config.json — world-readable, no secrets.
* secrets.json — 0600, profile name -> password.
* people.json — 0600, profile name -> person -> password of their own.

Both are written atomically, secrets first, so a crash can lose at most the
change being made. A corrupt config.json is backed up rather than silently
replaced with defaults, so profiles are never destroyed by a bad write.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, Optional, Union

from ..core import fsutil, paths
from ..schema import Config
from . import model

logger = logging.getLogger(__name__)


class _Unreadable:
    """Sentinel: the secrets file exists but we aren't allowed to read it."""


UNREADABLE = _Unreadable()


def _read_json(path: Path) -> Optional[Dict[str, object]]:
    with open(path, encoding="utf-8") as f:
        data: object = json.load(f)
    return data if isinstance(data, dict) else None


def _load_secrets() -> Union[Dict[str, object], _Unreadable]:
    try:
        return _read_json(paths.SECRETS_PATH) or {}
    except FileNotFoundError:
        return {}
    except PermissionError:
        return UNREADABLE
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("%s is corrupted; passwords must be set again.", paths.SECRETS_PATH)
        return {}


def _backup_corrupt(path: Path) -> None:
    if os.geteuid() != 0:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.corrupt-{stamp}")
    try:
        os.replace(path, backup)
        logger.warning("Moved the unreadable file to %s", backup)
    except OSError:
        pass  # couldn't move it aside; the warning above still tells the user


def load() -> Config:
    """Load the config. Passwords are ``None`` when the caller can't read secrets."""
    raw: Dict[str, object] = {}
    try:
        raw = _read_json(paths.CONFIG_PATH) or {}
    except FileNotFoundError:
        pass  # first run: no config yet, defaults apply
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("%s is corrupted; using defaults.", paths.CONFIG_PATH)
        _backup_corrupt(paths.CONFIG_PATH)

    config = model.normalize(raw)
    stored = _load_secrets()
    for name, profile in config["profiles"].items():
        if isinstance(stored, _Unreadable):
            profile["password"] = None
        else:
            password = stored.get(name)
            if isinstance(password, str) and password not in model.INSECURE_PASSWORDS:
                profile["password"] = password
    config["password"] = config["profiles"][config["active_profile"]]["password"]

    # Migrate files written by older versions (plaintext passwords, runtime keys).
    needs_migration = model.had_legacy_runtime_keys(raw) or _has_plaintext_password(raw)
    if needs_migration and not isinstance(stored, _Unreadable) and os.geteuid() == 0:
        save(config)
    return config


def _all_people() -> Dict[str, Dict[str, str]]:
    try:
        data = _read_json(paths.PEOPLE_PATH) or {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return {
        profile: {str(name): secret for name, secret in people.items() if isinstance(secret, str)}
        for profile, people in data.items()
        if isinstance(people, dict)
    }


def load_people(profile: str) -> Dict[str, str]:
    """Name -> password, of the people with one of their own in ``profile``; {} if not readable (root only)."""
    return _all_people().get(profile, {})


def save_person(config: Config, profile: str, name: str, password: Optional[str]) -> None:
    """Save the password of ``name`` (None: forget it), and forget those of profiles that are gone."""
    people = {each: known for each, known in _all_people().items() if each in config["profiles"]}
    own = {person: known for person, known in people.get(profile, {}).items() if person != name}
    people[profile] = {**own, name: password} if password is not None else own
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    fsutil.atomic_write(paths.PEOPLE_PATH, json.dumps(people, indent=2) + "\n", mode=0o600)


def configured(config: Config) -> bool:
    """Is there a password for the active profile? Who may not read it learns whether there is any."""
    if config["password"] or os.access(paths.SECRETS_PATH, os.R_OK):
        return config["password"] is not None
    try:
        return paths.SECRETS_PATH.stat().st_size > len("{}\n")
    except OSError:
        return False


def _has_plaintext_password(raw: Mapping[str, object]) -> bool:
    profiles = raw.get("profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    return "password" in raw or any(isinstance(p, dict) and "password" in p for p in profiles.values())


def save(config: Config) -> None:
    config = model.normalize(config)
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)

    stored = {name: p["password"] for name, p in config["profiles"].items() if p["password"]}
    fsutil.atomic_write(paths.SECRETS_PATH, json.dumps(stored, indent=2) + "\n", mode=0o600)

    public: Dict[str, object] = {key: value for key, value in config.items() if key != "password"}
    public["profiles"] = {
        name: {key: value for key, value in profile.items() if key != "password"}
        for name, profile in config["profiles"].items()
    }
    fsutil.atomic_write(paths.CONFIG_PATH, json.dumps(public, indent=2) + "\n", mode=0o644)
