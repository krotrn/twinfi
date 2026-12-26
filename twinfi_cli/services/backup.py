"""Every setting in one document: to keep, or to take to another computer."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from .. import __version__
from ..config import model, store, validate, window
from ..core.errors import SetupError, TwinfiError, UsageError
from ..hw import interfaces
from ..schema import BackupJson, Config, ScheduleJson, ScheduleTimes, conforms
from . import lifecycle, schedule
from .autostart import detect_init

FORMAT = 1  # of the document; one with a higher number is a newer twinfi's
MAX_BYTES = 10_000_000  # far more than any settings


def make() -> str:
    """The settings of every profile, with all passwords, and the schedule (root)."""
    config = store.load()
    names = list(config["profiles"])
    document: BackupJson = {
        "twinfi_backup": FORMAT,
        "version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": store.public(config),
        "passwords": {name: p["password"] for name, p in config["profiles"].items() if p["password"]},
        "people": {name: own for name in names if (own := store.load_people(name))},
        "guests": {name: own for name in names if (own := store.load_guest(name))},
        "schedule": schedule.info(),
    }
    return json.dumps(document, indent=2) + "\n"


def make_checked() -> str:
    """:func:`make`; TwinfiError if part of the settings can't be read, so wouldn't be in it."""
    damaged = store.damaged()
    if damaged:
        raise TwinfiError(
            f"{damaged[0]} is damaged, so a backup would lack what is in it.",
            hints=["Set those settings again, or restore an earlier backup, and then make a new one."],
        )
    return make()


def restore(text: str, undo: bool = False) -> Tuple[ScheduleJson, List[str]]:
    """Put the settings of the backup ``text`` in place of those there are, which are kept in
    ``paths.BEFORE_RESTORE``. ``undo``: ``text`` is from there, so it is taken as it is. Its schedule,
    for :func:`restore_schedule`, and notes on what this computer can't have. UsageError, with nothing
    changed, if it isn't a backup. The caller holds the command lock."""
    document = _read(text)
    config, notes = (model.normalize(document["config"]), []) if undo else _config(document)
    people = {name: _people(config, name, own) for name, own in document["people"].items()}
    guests = {name: _guest(own) for name, own in document["guests"].items()}
    for name, profile in config["profiles"].items():
        password = document["passwords"].get(name)
        profile["password"] = validate.password(password) if password is not None else None
        if not undo:
            _keep_apart(name, profile["password"], people.get(name, {}), guests.get(name, {}))
    if document["schedule"] is not None:
        _schedule(document["schedule"])
    _keep_running_profile(config)
    now = make()
    try:
        # The same settings again (the schedule may have failed): what was there before stays for --undo.
        store.replace(config, people, guests, None if _settings(now) == _settings(text) else now)
    except OSError as exc:
        raise SetupError(f"Could not save the settings: {exc.strerror}. They are as they were.") from exc
    return document["schedule"], notes


def _settings(text: str) -> Tuple[Config, Dict[str, str], object, object]:
    document = _read(text)
    return model.normalize(document["config"]), document["passwords"], document["people"], document["guests"]


def _keep_apart(profile: str, password: Optional[str], people: Dict[str, str], guest: Dict[str, str]) -> None:
    """UsageError if a guest, or a person whose password is taken away, could join with another's password."""
    passwords = [password, *people.values(), guest.get("password")]
    known = [p for p in passwords if p is not None]
    if len(set(known)) < len(known):
        raise UsageError(f"In this backup, two passwords of profile '{profile}' are the same: change one first.")


def _keep_running_profile(config: Config) -> None:
    """UsageError if the running hotspot's profile isn't in ``config``: another's limits would hold for it."""
    st = lifecycle.current()
    if st is not None and st.profile is not None and st.profile not in config["profiles"]:
        raise UsageError(
            f"The hotspot runs profile '{st.profile}', which isn't in the backup.",
            hints=["Stop it first: sudo twinfi stop"],
        )


def _schedule(wanted: ScheduleTimes) -> window.Schedule:
    return window.parse(f"{wanted['on']}-{wanted['off']}", wanted["days"])


def restore_schedule(wanted: ScheduleJson, find_binary: Callable[[], str]) -> List[str]:
    """Have the hotspot start and stop as ``wanted`` says, or by hand only; notes on what went wrong.
    A scheduled start may be waiting for the command lock, so the caller doesn't hold it."""
    if wanted == schedule.info():
        return []
    try:
        if wanted is None:
            schedule.remove()
        elif detect_init() != "systemd":
            return ["The schedule wasn't restored: it needs systemd timers."]
        else:
            schedule.leave_to_nixos()
            schedule.install(_schedule(wanted), find_binary())
    except (TwinfiError, OSError) as exc:
        reason = exc.message if isinstance(exc, TwinfiError) else exc.strerror
        return [f"The schedule wasn't restored: {reason}"]
    return []


def _read(text: str) -> BackupJson:
    try:
        document: object = json.loads(text)
    except ValueError:
        document = None
    number: object = document.get("twinfi_backup") if isinstance(document, dict) else None
    if isinstance(number, int) and number > FORMAT:
        raise UsageError("A newer twinfi made this backup.", hints=["Update twinfi first: sudo twinfi update"])
    if number != FORMAT or not conforms(document, BackupJson):
        raise UsageError("That isn't a twinfi backup, or it is damaged.")
    return document


def _config(document: BackupJson) -> Tuple[Config, List[str]]:
    """The backup's configuration, checked like settings typed in, and what had to change for this computer."""
    config, notes = model.normalize(document["config"]), []
    st = lifecycle.current()
    here = {*(i.name for i in interfaces.list_wifi_interfaces()), *([st.base_interface] if st is not None else [])}
    for name, profile in config["profiles"].items():
        validate.profile_name(name)  # shells complete it
        validate.ssid(profile["ssid"])
        validate.channel(profile["channel"])
        interface = validate.interface(profile["interface"])
        if interface is not None and interface not in here:
            notes.append(f"Profile '{name}' was for {interface}, which isn't here: it picks a card itself now.")
            interface = None
        profile["interface"] = interface
    return model.normalize({**config, "profiles": config["profiles"]}), notes


def _people(config: Config, profile: str, own: Dict[str, str]) -> Dict[str, str]:
    names = config["profiles"][profile]["people"] or [] if profile in config["profiles"] else []
    return {name: validate.password(password) for name, password in own.items() if name in names}


def _guest(own: Dict[str, str]) -> Dict[str, str]:
    if set(own) != {"ssid", "password"}:
        raise UsageError("That isn't a twinfi backup, or it is damaged.")
    return {"ssid": validate.ssid(own["ssid"]), "password": validate.password(own["password"])}
