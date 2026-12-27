"""people: passwords of their own, for people or devices, next to the hotspot's."""

from __future__ import annotations

import json
import os
from typing import Optional

from .. import state as state_store
from ..config import model, store, validate
from ..core import output
from ..core.errors import TwinfiError, UsageError
from ..schema import Join, PersonJson
from ..services import hotspot
from .args import Args, required
from .config import read_password_stdin
from .qr import show_code


def cmd_people(args: Args) -> int:
    if args.action == "add":
        return _add(required(args.name, "the name"), args.password_stdin, args.json)
    if args.action == "remove":
        return _remove(required(args.name, "the name"))
    if args.action == "show":
        return _show(required(args.name, "the name"), args.json)
    return _list()


def _list() -> int:
    live = hotspot.current()
    if live is not None and os.geteuid() == 0:  # hostapd tells only root; otherwise what the watcher saw
        hotspot.note_people(live)
    status = hotspot.status()
    running = status["hotspot"]
    people = model.profile_or_active(store.load(), running["profile"] if running else None)["people"] or []
    for name in people:
        devices = [c["name"] or c["hostname"] or c["mac"] for c in status["clients"] if c["person"] == name]
        output.detail(f"{name}  {', '.join(devices)}" if devices else name)
    if not people:
        output.info("Everyone uses the hotspot's password. Give someone their own: sudo twinfi people add NAME")
    elif live is not None and state_store.load_people_seen() is None:
        output.hint("To see their devices: sudo twinfi people")
    return 0


def _add(name: str, password_stdin: bool, as_json: bool) -> int:
    hotspot.require_root("Adding a password")
    name = validate.person(name)
    given = validate.password(read_password_stdin(f"New password for {name}: ")) if password_stdin else None
    with hotspot.changing("people"):
        running = hotspot.current()
        profile = running.profile if running else None
        hotspot.remember_person(name, given or validate.generate_password(), profile)
        message = hotspot.apply_people()
        join = _join(name, profile)
    if as_json:
        output.reveal_document(_document(join))
        return 0
    output.ok(f"{name} has a password of their own")
    show_code(join)
    if message:
        output.info(message)
    return 0


def _show(name: str, as_json: bool) -> int:
    hotspot.require_root("Showing a password")
    running = hotspot.current()
    join = _join(name, running.profile if running else None)
    if as_json:
        output.reveal_document(_document(join))
        return 0
    output.head(f"twinfi — Join as {name}")
    show_code(join)
    problem = hotspot.people_problem()
    if problem is not None:
        output.warn(f"This password doesn't work yet. {problem}")
    output.blank()
    return 0


def _document(join: Join) -> str:
    document: PersonJson = {"join": join, "problem": hotspot.people_problem()}
    return json.dumps(document, indent=2)


def _join(name: str, profile: Optional[str]) -> Join:
    """The network and the password ``name`` joins it with."""
    config = store.load()
    name = model.person_named(config, name, profile)
    own = store.load_people(profile or model.active_name(config)).get(name)
    if own is None:
        raise TwinfiError(
            f"The password of {name} is lost.", hints=[f"Remove and add them: sudo twinfi people remove '{name}'"]
        )
    settings = model.profile_or_active(config, profile)
    on_air = hotspot.join_details(config) if hotspot.current() else None
    if on_air is not None:  # the profile may have changed since the start
        return {"ssid": on_air["ssid"], "password": own, "hidden": on_air["hidden"]}
    return {"ssid": settings["ssid"], "password": own, "hidden": settings["hidden"]}


def _remove(name: str) -> int:
    hotspot.require_root("Removing a password")
    with hotspot.changing("people"):
        running = hotspot.current()
        profile = running.profile if running else None
        try:
            name = model.person_named(store.load(), name, profile)
        except UsageError:
            hotspot.apply_people()  # it may have failed after the last removal
            raise
        hotspot.remember_person(name, None, profile)
        message = hotspot.apply_people()
    output.ok(f"{name}'s password doesn't work any more")
    if message:
        output.info(message)
    return 0
