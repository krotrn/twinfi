"""guest: a second network for guests, apart from your own devices."""

from __future__ import annotations

import json
from typing import Optional

from ..config import model, store, validate
from ..core import output
from ..schema import PersonJson
from ..services import hotspot
from .args import Args
from .config import read_password_stdin
from .qr import show_code


def cmd_guest(args: Args) -> int:
    if args.action == "on":
        return _on(args.name, args.password_stdin, args.json)
    if args.action == "off":
        return _off()
    if args.action == "show":
        return _show(args.json)
    return _list()


def _running_profile() -> Optional[str]:
    running = hotspot.current()
    return running.profile if running is not None else None


def _list() -> int:
    status = hotspot.status()
    running = status["hotspot"]
    ssid = model.profile_or_active(store.load(), running["profile"] if running else None)["guest_ssid"]
    if ssid is None:
        output.info("There is no guest network. Turn it on: sudo twinfi guest on")
        return 0
    problem = hotspot.guest_problem()
    if problem is not None:
        output.warn(f"Guest network '{ssid}' isn't on the air. {problem}")
    else:
        output.ok(f"Guest network '{ssid}'" + ("" if running else ", when the hotspot runs"))
    for client in status["clients"]:
        if client["guest"]:
            output.detail(client["name"] or client["hostname"] or client["mac"])
    return 0


def _on(ssid: Optional[str], password_stdin: bool, as_json: bool) -> int:
    hotspot.require_root("Turning on the guest network")
    ssid = validate.ssid(ssid) if ssid is not None else None
    given = validate.password(read_password_stdin("New guest network password: ")) if password_stdin else None
    with hotspot.changing("guest"):
        problem = hotspot.turn_on_guest(ssid, given, _running_profile())
    return _present(problem, as_json, "The guest network is on" if hotspot.current() else "Guest network saved")


def _show(as_json: bool) -> int:
    hotspot.require_root("Showing a password")
    return _present(hotspot.guest_problem(), as_json, "")


def _present(problem: Optional[str], as_json: bool, done: str) -> int:
    join = hotspot.guest_join(_running_profile())
    if as_json:
        document: PersonJson = {"join": join, "problem": problem}
        output.reveal_document(json.dumps(document, indent=2))
        return 0
    if done and problem is None:
        output.ok(done)
    show_code(join)
    if problem is not None:
        output.warn(f"Guests can't join it yet. {problem}")
    else:
        output.info("Guests reach the internet, not your devices, this computer or each other.")
    return 0


def _off() -> int:
    hotspot.require_root("Turning off the guest network")
    with hotspot.changing("guest"):
        was_on = hotspot.turn_off_guest(_running_profile())
    if was_on:
        output.ok("The guest network is off")
        output.info("Its name and password are kept: sudo twinfi guest on")
    else:
        output.info("There is no guest network.")
    return 0
