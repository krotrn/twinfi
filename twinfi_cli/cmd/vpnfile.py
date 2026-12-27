"""vpn import, connect, disconnect and delete: the VPNs added from a file."""

from __future__ import annotations

import getpass
import os
import stat
import sys
from pathlib import Path
from typing import List, Optional

from ..config import model, store, vpnfile
from ..core import output
from ..core.errors import SettingsLost, SetupError, TwinfiError, UsageError
from ..net import nmvpn
from ..services import hotspot, vpnfiles
from .args import Args, required


def import_file(args: Args) -> int:
    hotspot.require_root("Adding a VPN")
    file = required(args.file, "the VPN's file")
    vpn = _read(file)
    name = vpnfile.valid_name(args.name) if args.name is not None else vpnfile.name_for(file)
    vpnfiles.require_free(name)  # before anyone types a password
    if isinstance(vpn, vpnfile.OpenVpn):
        vpn = _signed(vpn, name, args.username, args.password_stdin, may_ask=file != "-")
    with hotspot.changing("vpn"):
        vpnfiles.add(vpn, name)
    for note in vpn.notes:
        output.warn(note)
    if args.no_connect:
        output.ok(f"Added the VPN {name}")
        output.hint(f"Connect it: sudo twinfi vpn connect {name}")
        return 0
    try:
        doubt = _connect(name, args.log)
    except nmvpn.LoginRefused as exc:
        vpnfiles.take_back(name)
        raise SetupError(f"{exc.message} The VPN wasn't added.", hints=exc.hints) from exc
    except vpnfiles.Stopped:
        raise
    except SetupError as exc:
        output.ok(f"Added the VPN {name}")
        output.warn(f"It isn't connected yet. {exc.message}")
        for hint in exc.hints:
            output.hint(hint)
        output.hint("twinfi tries again while the hotspot runs.")
        return 0
    output.ok(f"Added the VPN {name}, and connected it")
    _tell_more(name, doubt)
    return 0


def connect(name: Optional[str], log: bool = False) -> int:
    hotspot.require_root("Connecting a VPN")
    name = vpnfiles.named(name).name
    doubt = _connect(name, log)
    output.ok(f"Connected the VPN {name}")
    _tell_more(name, doubt)
    return 0


def disconnect(name: Optional[str]) -> int:
    hotspot.require_root("Disconnecting a VPN")
    name = vpnfiles.disconnect(name)
    _follow()
    output.ok(f"Disconnected the VPN {name}. It stays so until: sudo twinfi vpn connect {name}")
    if _setting() in (name, "auto") and hotspot.vpn_through() is None:
        output.warn("The hotspot's devices that go through it have no internet meanwhile.")
    return 0


def delete(name: Optional[str]) -> int:
    hotspot.require_root("Deleting a VPN")
    name = required(name, "the VPN's name")
    with hotspot.changing("vpn"):
        vpnfiles.delete(name)
    _follow()
    output.ok(f"Deleted the VPN {name}")
    return 0


def _connect(name: str, log: bool) -> Optional[str]:
    output.info(f"Connecting the VPN {name}…")
    try:
        return vpnfiles.connect(name, _say if log else None)
    finally:
        _follow()  # the one from before is gone, if not another is there


def _say(line: str) -> None:
    try:
        print(line, flush=True)  # now: the app shows each as it comes
    except BrokenPipeError:
        pass  # the app was closed: the VPN is still to be connected


def _follow() -> None:
    """Send the devices there now, not when the watcher looks next."""
    if hotspot.current() is None:
        return
    try:
        with hotspot.changing("vpn"):
            hotspot.mend_vpn()
    except SettingsLost:
        pass  # the watcher follows the VPN by what it remembers
    except TwinfiError as exc:  # only told: how the command itself went matters more
        output.warn(exc.message)
        for hint in exc.hints:
            output.hint(hint)


def _setting() -> Optional[str]:
    running = hotspot.current()
    return model.profile_or_active(store.load(), running.profile if running is not None else None)["vpn"]


def _tell_more(name: str, doubt: Optional[str]) -> None:
    if doubt is not None:
        output.warn(doubt)
    setting = _setting()
    if setting is None:
        output.hint(f"Send the hotspot's devices through it: sudo twinfi vpn on {name}")
    elif setting not in (name, "auto"):
        output.warn(f"The hotspot's devices go through {setting}. To send them here: sudo twinfi vpn on {name}")


# ── the file, and what it doesn't say ─────────────────────────────────────────


def _read(file: str) -> vpnfile.VpnFile:
    if file == "-":
        return vpnfile.read(vpnfile.decode(sys.stdin.read(vpnfile.LARGEST + 1).encode(errors="surrogateescape")))
    path = Path(file)
    try:
        data = _content(path)
    except OSError as exc:
        why = "There is no such file" if isinstance(exc, FileNotFoundError) else f"Could not read it: {exc.strerror}"
        raise UsageError(f"{why}: {file}") from exc
    return vpnfile.read(vpnfile.decode(data), lambda name: _content(path.parent / name, link=Path(name).is_absolute()))


def _content(path: Path, link: bool = True) -> bytes:
    if path.is_symlink() and not link:
        raise OSError(0, "it is a link to another file")
    opened = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (0 if link else os.O_NOFOLLOW))
    try:
        if not stat.S_ISREG(os.fstat(opened).st_mode):
            raise OSError(0, "it isn't a file")  # a device or a pipe might never end
        with open(opened, "rb", closefd=False) as file:
            return file.read(vpnfile.LARGEST + 1)
    finally:
        os.close(opened)


def _signed(
    vpn: vpnfile.OpenVpn, name: str, username: Optional[str], from_stdin: bool, may_ask: bool
) -> vpnfile.OpenVpn:
    """``vpn`` with the login it needs: from the options, from its file, or asked for."""
    login = vpn.login
    user, password, passphrase = username or login.name, login.password, login.passphrase
    if username is not None and username != login.name:
        password = ""  # it was another one's
    if from_stdin:
        if not may_ask:
            raise UsageError("The file and the password can't both come from standard input.")
        given = _lines_from_stdin()
        if vpn.asks_login:
            password = given.pop(0) if given else ""
        passphrase = given[0] if given else passphrase
    if may_ask and not from_stdin and sys.stdin.isatty():
        if vpn.asks_login:
            user = user or input(f"Name to sign in to {name} with: ").strip()
            password = password or getpass.getpass("Password: ")
        if (vpn.locked or vpn.may_be_locked) and not passphrase:
            passphrase = getpass.getpass("Password of the key" + ("" if vpn.locked else " (Enter: none)") + ": ")
    signed = vpn.with_login(vpnfile.Login(user, password, passphrase))
    missing = signed.missing()
    if missing:
        what = {"name": "a name", "password": "a password", "passphrase": "the password of its key"}[missing[0]]
        raise UsageError(
            f"The VPN asks for {what}.",
            hints=["Run it in a terminal to be asked, or give --username NAME --password-stdin"],
        )
    return signed


def _lines_from_stdin() -> List[str]:
    if sys.stdin.isatty():
        return [getpass.getpass("Password: ")]
    return [line.rstrip("\r\n") for line in (sys.stdin.readline(), sys.stdin.readline()) if line]
