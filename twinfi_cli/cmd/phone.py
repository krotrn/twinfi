"""phone: a page that controls the hotspot, for the phones you allow."""

from __future__ import annotations

import json
from typing import List, Optional

from ..config import store, validate
from ..core import lock, output
from ..core.errors import UsageError
from ..services import hotspot, phone
from ..share import qr_text
from .args import Args, required
from .clients import mac_of
from .config import read_password_stdin
from .service import twinfi_binary


def cmd_phone(args: Args) -> int:
    if args.action == "serve":
        hotspot.require_root("Serving the page for phones")
        return phone.serve(twinfi_binary())
    if args.action in (None, "show"):
        return _show(args.json)
    hotspot.require_root("Changing who controls the hotspot")
    with lock.command_lock("phone"):
        if args.action == "on":
            return _on(args.devices or [], args.password_stdin, args.json)
        if args.action == "off":
            return _off()
        if args.action == "password":
            return _password(args.password_stdin, args.json)
        client = required(args.client, "the phone (MAC, IP or name)")
        return _add(client) if args.action == "add" else _remove(client)


def _name(mac: str) -> str:
    name = store.load()["device_names"].get(mac)
    return f"{name} ({mac})" if name else mac


def _new_password(from_stdin: bool) -> str:
    if from_stdin:
        password = validate.password(read_password_stdin("New password for the page for phones: "))
    else:
        password = validate.generate_password()
    phone.set_password(password)
    return password


def _on(phones: List[str], password_stdin: bool, as_json: bool) -> int:
    devices = [*phone.load().devices, *(mac_of(each) for each in phones)]
    if not devices:
        raise UsageError(
            "Which phone may control the hotspot?",
            hints=[
                "Connect it to the hotspot, then: sudo twinfi phone on PHONE",
                "See what it is called: twinfi clients",
            ],
        )
    st = hotspot.current()
    ip = phone.ip_of(st)
    if ip:
        phone.ensure_certificate(ip)  # says now if that can't be done
    password = _new_password(password_stdin) if password_stdin or not phone.has_password() else None
    phone.save(on=True, devices=devices)
    return _present(password, as_json, "Your phone can control the hotspot")


def _password(password_stdin: bool, as_json: bool) -> int:
    return _present(_new_password(password_stdin), as_json, "The page has a new password")


def _present(password: Optional[str], as_json: bool, done: str) -> int:
    if as_json:
        output.reveal_document(json.dumps(phone.info(password), indent=2))
        return 0
    output.ok(done)
    _tell()
    if password is not None:
        output.reveal_secret("Password", password)
        output.info("It isn't kept where it can be read. If you forget it: sudo twinfi phone password")
    return 0


def _show(as_json: bool) -> int:
    if as_json:
        print(json.dumps(phone.info(), indent=2))
        return 0
    if not phone.load().on:
        output.info("Phones can't control the hotspot. Let one: sudo twinfi phone on PHONE")
        return 0
    _tell()
    return 0


def _tell() -> None:
    now = phone.info()
    if not now["on"]:
        output.info("Phones can't open it: it is off. Turn it on: sudo twinfi phone on")
        return
    for mac in now["devices"]:
        output.detail(_name(mac))
    if now["address"] is None and hotspot.current() is not None:
        output.warn("The hotspot has no address yet, so the page has none.")
        return
    if now["address"] is None:
        output.info("The hotspot is off. twinfi phone shows the page's address once it runs.")
        return
    if now["problem"] is not None:
        output.warn(f"The page can't be opened now. {now['problem']}")
    code = qr_text(now["address"])
    if code is not None:
        output.detail(code.rstrip("\n").replace("\n", "\n     "))
    output.info(f"On the phone, connected to the hotspot, open {now['address']}")
    output.info("The first time, the browser warns that it doesn't know the certificate: this computer made it itself.")
    if now["fingerprint"] is not None:
        output.detail(f"Its SHA-256 fingerprint: {now['fingerprint']}")


def _off() -> int:
    settings = phone.load()
    phone.save(on=False, devices=settings.devices)
    output.ok("Phones can't control the hotspot any more" if settings.on else "Phones couldn't control the hotspot")
    return 0


def _add(client: str) -> int:
    settings, mac = phone.load(), mac_of(client)
    phone.save(settings.on, [*settings.devices, mac])
    output.ok(f"{_name(mac)} may control the hotspot")
    if not settings.on:
        output.info("The page is off. Turn it on: sudo twinfi phone on")
    return 0


def _remove(client: str) -> int:
    settings, mac = phone.load(), mac_of(client)
    if mac not in settings.devices:
        output.info(f"{_name(mac)} couldn't control the hotspot.")
        return 0
    left = [each for each in settings.devices if each != mac]
    phone.save(settings.on and bool(left), left)
    output.ok(f"{_name(mac)} can't control the hotspot any more")
    return 0
