"""Loading and saving configuration.

* config.json — world-readable, no secrets.
* secrets.json — 0600, profile name -> password.
* people.json — 0600, profile name -> person -> password of their own.
* guests.json — 0600, profile name -> the guest network's name and password.

They are written atomically, secrets first, so a crash can lose at most the
change being made. A corrupt config.json is backed up rather than silently
replaced with defaults, so profiles are never destroyed by a bad write.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple, Union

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


def _by_profile(path: Path) -> Dict[str, Dict[str, str]]:
    """Profile name -> what a file with secrets has for it; {} if not readable (root only)."""
    try:
        data = _read_json(path) or {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return {
        profile: {str(name): secret for name, secret in own.items() if isinstance(secret, str)}
        for profile, own in data.items()
        if isinstance(own, dict)
    }


def _save_by_profile(path: Path, config: Config, profile: str, own: Dict[str, str]) -> None:
    """Save ``own`` for ``profile``, and forget the profiles that are gone."""
    kept = {each: known for each, known in _by_profile(path).items() if each in config["profiles"]}
    kept[profile] = own
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    fsutil.atomic_write(path, json.dumps(kept, indent=2) + "\n", mode=0o600)


def load_people(profile: str) -> Dict[str, str]:
    """Name -> password, of the people with one of their own in ``profile``; {} if not readable (root only)."""
    return _by_profile(paths.PEOPLE_PATH).get(profile, {})


def save_person(config: Config, profile: str, name: str, password: Optional[str]) -> None:
    """Save the password of ``name`` (None: forget it)."""
    own = {person: known for person, known in load_people(profile).items() if person != name}
    _save_by_profile(paths.PEOPLE_PATH, config, profile, {**own, name: password} if password is not None else own)


def load_guest(profile: str) -> Dict[str, str]:
    """ "ssid" and "password" of the guest network of ``profile``, also while it is off; {} if it never had
    one, or if not readable (root only)."""
    return _by_profile(paths.GUESTS_PATH).get(profile, {})


def save_guest(config: Config, profile: str, ssid: str, password: str) -> None:
    """Save the name and password of the guest network of ``profile``."""
    _save_by_profile(paths.GUESTS_PATH, config, profile, {"ssid": ssid, "password": password})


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
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    for path, text, mode in _files(model.normalize(config)):
        fsutil.atomic_write(path, text, mode=mode)


def _files(config: Config) -> List[Tuple[Path, str, int]]:
    """The files ``config`` is kept in, with their text and permissions; the secrets first."""
    stored = {name: p["password"] for name, p in config["profiles"].items() if p["password"]}
    return [
        (paths.SECRETS_PATH, json.dumps(stored, indent=2) + "\n", 0o600),
        (paths.CONFIG_PATH, json.dumps(public(config), indent=2) + "\n", 0o644),
    ]


def public(config: Config) -> Dict[str, object]:
    """``config`` as config.json has it: without the passwords."""
    document: Dict[str, object] = {key: value for key, value in config.items() if key != "password"}
    document["profiles"] = {
        name: {key: value for key, value in profile.items() if key != "password"}
        for name, profile in config["profiles"].items()
    }
    return document


def replace(
    config: Config,
    people: Mapping[str, Dict[str, str]],
    guests: Mapping[str, Dict[str, str]],
    undo: Optional[str] = None,
) -> None:
    """Save everything anew: the configuration, and by profile what load_people and load_guest have;
    and ``undo`` in ``paths.BEFORE_RESTORE``. OSError, with nothing changed, if there is no room for all of it."""
    files = [
        *([(paths.BEFORE_RESTORE, undo, 0o600)] if undo is not None else []),
        (paths.PEOPLE_PATH, json.dumps(people, indent=2) + "\n", 0o600),
        (paths.GUESTS_PATH, json.dumps(guests, indent=2) + "\n", 0o600),
        *_files(model.normalize(config)),
    ]
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        for path, text, mode in files:
            fsutil.atomic_write(_new(path), text, mode=mode)
        for path, _text, _mode in files:
            os.replace(_new(path), path)
    finally:
        for path, _text, _mode in files:
            fsutil.remove(_new(path))


def _new(path: Path) -> Path:
    return path.with_name(f"{path.name}.new")


def damaged() -> List[Path]:
    """The settings' files that are there but can't be read; the loaders go on without them."""
    found = []
    for path in (paths.CONFIG_PATH, paths.SECRETS_PATH, paths.PEOPLE_PATH, paths.GUESTS_PATH):
        try:
            if _read_json(path) is None:
                found.append(path)
        except FileNotFoundError:
            pass  # nothing saved in it yet
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            found.append(path)
    return found
