"""The VPNs made from a file: adding, connecting and deleting them, and keeping the wanted one connected.

NetworkManager connects them (.net.nmvpn) and has the passwords. In /etc/twinfi/vpn there is, for each, what
everyone may know (NAME.json) and a folder for root alone with its certificates and keys. Its name is that of
its interface, so the setting for the hotspot's devices (.vpn) names it like any other VPN.

One at most is wanted: the one connected last, until someone disconnects it.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import ssl
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional

from .. import state as state_store
from ..config import store
from ..config.vpnfile import OpenVpn, VpnFile, valid_name
from ..core import fsutil, lock, paths
from ..core.errors import SetupError, UsageError
from ..net import nmvpn, vpnlink

ANSWER_SECONDS = 6.0  # how long a WireGuard server may take to answer
# How long to wait after each try that failed: a wrong password tried too often locks some accounts.
RETRY_SECONDS = (15.0, 30.0, 60.0, 120.0, 300.0, 600.0)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Imported:
    name: str
    kind: str  # "openvpn" or "wireguard"; "" if its record is damaged
    server: str
    wanted: bool  # connected while a hotspot runs, and again when it drops
    connecting: bool = False  # a command does so now, unless someone disconnects it meanwhile


class Stopped(SetupError):
    """Someone disconnected or deleted the VPN while it was being connected."""


def _record(name: str) -> Path:
    return paths.VPN_DIR / f"{name}.json"


def _folder(name: str) -> Path:
    return paths.VPN_DIR / name


def imported() -> List[Imported]:
    """Every VPN made from a file, by name. Anyone may ask."""
    try:
        found = sorted(path.stem for path in paths.VPN_DIR.glob("*.json"))
    except OSError:
        return []
    return [_read(name) for name in found if _is_name(name)]


def _is_name(name: str) -> bool:
    try:
        return valid_name(name) == name
    except UsageError:
        return False


def _read(name: str) -> Imported:
    try:
        said: object = json.loads(_record(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        said = None
    record: Dict[object, object] = said if isinstance(said, dict) else {}
    kind, server = record.get("kind"), record.get("server")
    return Imported(
        name=name,
        kind=kind if isinstance(kind, str) else "",
        server=server if isinstance(server, str) else "",
        wanted=record.get("wanted") is True,
        connecting=record.get("connecting") is True,
    )


def _write(vpn: Imported) -> None:
    record = {"kind": vpn.kind, "server": vpn.server, "wanted": vpn.wanted, "connecting": vpn.connecting}
    fsutil.atomic_write(_record(vpn.name), json.dumps(record, indent=2) + "\n", mode=0o644)


def _want(vpn: Imported, wanted: bool, connecting: bool = False) -> None:
    if (vpn.wanted, vpn.connecting) != (wanted, connecting):
        _write(replace(vpn, wanted=wanted, connecting=connecting))


def named(name: Optional[str]) -> Imported:
    """The VPN ``name``, or the only one there is; UsageError without it."""
    known = imported()
    if name is None and len(known) == 1:
        return known[0]
    found = next((vpn for vpn in known if vpn.name == name), None)
    if found is not None:
        return found
    names = ", ".join(vpn.name for vpn in known)
    if not known:
        raise UsageError("No VPN was added from a file.", hints=["Add one: sudo twinfi vpn import FILE"])
    raise UsageError(f"Which VPN? {names}" if name is None else f"{name} wasn't added from a file. These were: {names}")


# ── adding and deleting ───────────────────────────────────────────────────────


def require_free(name: str) -> None:
    """UsageError if something has the ``name`` already."""
    again = [f"Give it another name: sudo twinfi vpn import FILE --name {name[:13]}-2"]
    if any(vpn.name == name for vpn in imported()):
        raise UsageError(
            f"There is a VPN {name} already.", hints=[*again, f"Or delete that one: sudo twinfi vpn delete {name}"]
        )
    if state_store.interface_exists(name):
        raise UsageError(f"This computer has a network interface {name} already.", hints=again)


def add(vpn: VpnFile, name: str) -> None:
    """Make the connection ``name`` of ``vpn``; nothing is left of it if that fails. It isn't connected yet.
    The caller holds the command lock."""
    require_free(valid_name(name))
    missing = vpn.missing()
    if missing:
        raise UsageError(f"The VPN needs a {missing[0]}.")
    nmvpn.require_networkmanager()
    try:
        _make(vpn, name)
        _write(Imported(name, vpn.kind, vpn.server, wanted=False))
    except BaseException:
        _forget(name)
        raise


def _make(vpn: VpnFile, name: str) -> None:
    if not isinstance(vpn, OpenVpn):
        nmvpn.install(name, nmvpn.for_wireguard(name, vpn))
        return
    folder = _folder(name)
    paths.VPN_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    if folder.exists():
        shutil.rmtree(folder)  # of an import that was cut off: there is no record of it
    folder.mkdir(mode=0o700)
    where = {}
    for option, data in vpn.files.items():
        path = folder / (f"{option}.p12" if option == "pkcs12" else f"{option}.pem")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(data)
        where[option] = str(path)
    _check_key(vpn, where)
    nmvpn.install(name, nmvpn.for_openvpn(name, vpn, where, folder))


def _check_key(vpn: OpenVpn, where: Dict[str, str]) -> None:
    """UsageError if the key can't be opened or isn't the certificate's: OpenVPN would only stop, and
    NetworkManager say that the reason is unknown."""
    if not {"cert", "key"} <= set(where):
        return
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.set_ciphers("ALL:@SECLEVEL=0")  # an old, short key is the VPN's business
        # a function: without a password, OpenSSL would ask for one in the terminal
        context.load_cert_chain(where["cert"], where["key"], lambda: vpn.login.passphrase)
    except (ssl.SSLError, ValueError) as exc:
        if getattr(exc, "reason", None) == "KEY_VALUES_MISMATCH":
            raise UsageError("The VPN's key isn't the one of its certificate: the file is damaged.") from None
        if vpn.locked:
            raise UsageError("That isn't the password of the VPN's key, or the key is damaged.") from None
        logger.info("the VPN's key can't be checked: %s", exc)  # OpenVPN may know more kinds


def _forget(name: str) -> None:
    nmvpn.remove(name)
    shutil.rmtree(_folder(name), ignore_errors=True)
    fsutil.remove(_record(name))


def delete(name: str) -> None:
    """Disconnect the VPN and delete all there is of it. UsageError while devices are to go through it.
    The caller holds the command lock."""
    vpn = named(name)
    users = sorted(profile for profile, settings in store.load()["profiles"].items() if settings["vpn"] == vpn.name)
    if users:
        raise UsageError(
            f"The hotspot's devices go through {vpn.name} (profile {', '.join(users)}).",
            hints=["First let them use another, or none: sudo twinfi vpn off"],
        )
    _forget(vpn.name)


def delete_all() -> List[str]:
    """Delete every VPN made from a file, for uninstalling twinfi; their names."""
    names = [vpn.name for vpn in imported()]
    for name in names:
        _forget(name)
    return names


# ── connecting ────────────────────────────────────────────────────────────────


def connect(name: Optional[str]) -> Optional[str]:
    """Connect the VPN instead of the others made from a file, and keep it so. What may be wrong though it is
    connected. LoginRefused, and it isn't tried again, but the one
    from before is; another SetupError, and it is, while a hotspot runs."""
    nmvpn.require_networkmanager()
    with lock.command_lock("vpn"):
        vpn = named(name)
        before = next((each for each in imported() if each.wanted and each.name != vpn.name), None)
        for other in imported():
            if other.name != vpn.name:
                _stop(other)
        _want(vpn, False, connecting=True)  # not wanted yet: else the watcher would connect it at the same time
    failed: Optional[SetupError] = None
    try:
        nmvpn.up(vpn.name)  # without the lock: it may take a minute, and someone may change their mind
    except SetupError as exc:
        failed = exc
    with lock.command_lock("vpn"):
        _settle(vpn.name, before, failed)
    if failed is not None:
        raise failed
    return _silence(vpn) if vpn.kind == "wireguard" else None


def _settle(name: str, before: Optional[Imported], failed: Optional[SetupError]) -> None:
    """Note how connecting ended. Stopped if someone disconnected it meanwhile."""
    now = next((each for each in imported() if each.name == name), None)
    if now is None or not (now.connecting or now.wanted):
        if failed is None:
            nmvpn.down(name)
        raise Stopped(f"The VPN {name} was disconnected meanwhile.")
    refused = isinstance(failed, nmvpn.LoginRefused)
    _want(now, not refused)
    if refused and before is not None and _record(before.name).exists():
        # as it was: the hotspot's devices may go through that one
        _want(_read(before.name), True)
        nmvpn.start(before.name)


def _silence(vpn: Imported) -> Optional[str]:
    """A WireGuard VPN is up whether or not its server is there: send something, and see if any answer comes."""
    deadline = time.monotonic() + ANSWER_SECONDS
    while not nmvpn.received(vpn.name):
        if time.monotonic() >= deadline:
            return (
                f"{vpn.name} is on, but its server hasn't answered. If nothing loads: "
                f"sudo twinfi vpn disconnect {vpn.name}"
            )
        _knock(vpn.name)
        time.sleep(0.5)
    return None


def _knock(interface: str) -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode())
            probe.sendto(b"", (vpnlink.PROBE, 9))  # "discard": what matters is WireGuard's own greeting
    except OSError:
        pass  # no way there: then no answer comes either


def disconnect(name: Optional[str]) -> str:
    """Disconnect the VPN, until someone connects it again; its name."""
    if name is None:
        known = imported()
        on = [vpn.name for vpn in known if vpn.wanted or vpn.connecting or state_store.interface_exists(vpn.name)]
        if known and not on:
            raise UsageError("No VPN that was added from a file is connected.")
        name = on[0] if len(on) == 1 else None
    with lock.command_lock("vpn"):
        vpn = named(name)
        _stop(vpn)
    return vpn.name


def _stop(vpn: Imported) -> None:
    _want(vpn, False)  # first, so the watcher doesn't connect it again
    if state_store.interface_exists(vpn.name) or nmvpn.uuid_of(vpn.name) in nmvpn.active():
        nmvpn.down(vpn.name)


class Keeper:
    """Keeps the wanted VPN connected, for the watcher of a hotspot. It never waits for one."""

    def __init__(self) -> None:
        self._name = ""
        self._tries = 0
        self._next = float("-inf")

    def look(self, now: float) -> Optional[str]:
        """The name of the VPN if it is being connected now."""
        vpn = next((each for each in imported() if each.wanted), None)
        if vpn is None or vpn.name != self._name or state_store.interface_exists(vpn.name):
            self._name, self._tries, self._next = vpn.name if vpn is not None else "", 0, float("-inf")
        if vpn is None or state_store.interface_exists(vpn.name) or now < self._next:
            return None
        if nmvpn.uuid_of(vpn.name) in nmvpn.active():
            return None  # on its way
        self._next = now + RETRY_SECONDS[min(self._tries, len(RETRY_SECONDS) - 1)]
        self._tries += 1
        if not nmvpn.start(vpn.name):
            logger.warning("NetworkManager doesn't connect the VPN %s", vpn.name)
            return None
        return vpn.name
