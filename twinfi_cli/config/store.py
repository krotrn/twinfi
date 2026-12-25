"""Loading and saving configuration.

* config.json — world-readable, no secrets.
* secrets.json — 0600, profile name -> password.
* people.json — 0600, profile name -> person -> password of their own.
* guests.json — 0600, profile name -> the guest network's name and password.

They are written atomically, secrets first, so a crash can lose at most the
change being made. A corrupt config.json is backed up rather than silently
replaced with defaults, so profiles are never destroyed by a bad write; and
before anything is saved over lost settings, the other files are copied
(NAME.lost-TIME), as the defaults don't know the profiles they are about.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Container, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..core import fsutil, paths
from ..core.errors import SettingsLost, SetupError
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


def _with_secrets() -> List[Path]:
    return [paths.SECRETS_PATH, paths.PEOPLE_PATH, paths.GUESTS_PATH]


def _aside(path: Path, why: str) -> Path:
    """A name next to ``path`` that no file has."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    names = (f"{path.name}.{why}-{stamp}{again}" for again in ("", *(f"-{n}" for n in range(2, 1000))))
    return next(each for each in map(path.with_name, names) if not each.exists())


def _keep_lost(written: Sequence[Path], others: Sequence[Path] = (), profiles: Container[str] = ()) -> None:
    """Copy aside the files with secrets that a save is about to lose something of: of the ones ``written``
    those that are damaged, and once config.json is lost, all that name a profile not among ``profiles``.
    SetupError if one can't be: then nothing may be saved over it."""
    gone = lost()
    for path in (*written, *others):
        try:
            data = _read_json(path)
        except FileNotFoundError:
            continue
        except ValueError:
            data = None
        damaged = data is None and path in written
        if damaged or (gone and data is not None and any(name not in profiles for name in data)):
            copy = _aside(path, "lost")
            try:
                fsutil.copy_new(path, copy)
            except OSError as exc:
                raise SetupError(f"Nothing was saved: {path} couldn't be copied first ({exc.strerror}).") from exc
            logger.warning("Kept what was in %s in %s", path, copy)


def _backup_corrupt(path: Path) -> None:
    if os.geteuid() != 0:
        return
    backup = _aside(path, "corrupt")
    try:
        os.replace(path, backup)
        logger.warning("Moved the unreadable file to %s", backup)
    except OSError:
        pass  # couldn't move it aside; the warning above still tells the user


def _config_reads() -> Optional[bool]:
    """Can config.json be read? None: it isn't there."""
    try:
        return bool(_read_json(paths.CONFIG_PATH))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False


def lost() -> bool:
    """Is config.json missing or damaged? :func:`load` gives the defaults then, which no one chose."""
    return not _config_reads()


def wall_lost() -> bool:
    """Are the settings lost by which the hotspot keeps its devices to a VPN, or the last one did?"""
    return (paths.VPN_SHARED.exists() or paths.HAD_WALL.exists()) and lost()


def config_damaged() -> bool:
    """Was config.json there, but damaged? Also once :func:`load` moved it aside, until settings are saved again."""
    reads = _config_reads()
    return reads is False or (reads is None and any(paths.CONFIG_DIR.glob(f"{paths.CONFIG_PATH.name}.corrupt-*")))


def needs_someone() -> bool:
    """Are the settings lost so that no hotspot may start by itself? It would come back with the defaults.
    Missing ones only count after a hotspot that kept devices to a VPN: a fresh install has none either."""
    return config_damaged() or (paths.HAD_WALL.exists() and lost())


def begin_anew() -> None:
    """Take the defaults in place of a damaged config.json: someone started a hotspot with them."""
    if config_damaged():
        paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        config = load()
        _keep_lost([], _with_secrets(), config["profiles"])
        _path, text, mode = _files(config)[-1]
        fsutil.atomic_write(paths.CONFIG_PATH, text, mode=mode)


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
    _refuse_over_lost()
    _keep_lost([path], profiles=config["profiles"])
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
    """Save everything. SettingsLost as in _refuse_over_lost."""
    _refuse_over_lost()
    config = model.normalize(config)
    _keep_lost([paths.SECRETS_PATH], [paths.PEOPLE_PATH, paths.GUESTS_PATH], config["profiles"])
    paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    for path, text, mode in _files(config):
        fsutil.atomic_write(path, text, mode=mode)


def _refuse_over_lost() -> None:
    """SettingsLost if a save would put the defaults in place of lost settings that kept devices to a VPN: they
    would get past it. Commands are refused before they begin (cli.main); this is for what is lost since."""
    if wall_lost():
        raise SettingsLost(taken_down=not paths.VPN_SHARED.exists())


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
    _keep_lost(_with_secrets())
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
