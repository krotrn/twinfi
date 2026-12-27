"""The VPNs made from a file: adding, connecting and deleting them, and keeping the wanted one connected.

NetworkManager connects them (.net.nmvpn) and has the passwords. In /etc/twinfi/vpn there is, for each, what
everyone may know (NAME.json) and a folder for root alone with its certificates and keys. Its name is that of
its interface, so the setting for the hotspot's devices (.vpn) names it like any other VPN.

One at most is wanted: the one connected last, until someone disconnects it.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import shutil
import socket
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from .. import state as state_store
from ..config import store
from ..config.vpnfile import OpenVpn, VpnFile, WireGuard, valid_name
from ..core import fsutil, lock, paths
from ..core.errors import SetupError, TwinfiError, UsageError
from ..net import nmvpn, vpnlink, vpnlog
from ..schema import VPN_STEP

ANSWER_SECONDS = 6.0  # how long a WireGuard server may take to answer
# How long to wait after each try that failed: a wrong password tried too often locks some accounts.
RETRY_SECONDS = (15.0, 30.0, 60.0, 120.0, 300.0)
SETTLE_SECONDS = 60.0  # how long a command that connected one waits to note it: a start may hold the lock

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Imported:
    name: str
    kind: str  # "openvpn" or "wireguard"; "" if its record is damaged
    servers: List[str]
    wanted: bool  # connected while a hotspot runs, and again when it drops
    connecting: bool = False  # a command does so now, unless someone disconnects it meanwhile
    back: Optional[str] = None  # then: the VPN that was wanted before, for when it comes to nothing
    probe: Optional[str] = None  # an address that is reached through it, to see whether it works (WireGuard)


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
    servers = record.get("servers")

    def said_as_text(key: str) -> Optional[str]:
        value = record.get(key)
        return value if isinstance(value, str) else None

    return Imported(
        name=name,
        kind=said_as_text("kind") or "",
        servers=[each for each in servers if isinstance(each, str)] if isinstance(servers, list) else [],
        wanted=record.get("wanted") is True,
        connecting=record.get("connecting") is True,
        back=said_as_text("back"),
        probe=said_as_text("probe"),
    )


def _write(vpn: Imported) -> None:
    record = {key: value for key, value in asdict(vpn).items() if key != "name"}
    fsutil.atomic_write(_record(vpn.name), json.dumps(record, indent=2) + "\n", mode=0o644)


def _want(vpn: Imported, wanted: bool) -> None:
    after = replace(vpn, wanted=wanted, connecting=False, back=None)
    if after != vpn:
        _write(after)


def _wanted() -> Optional[Imported]:
    return next((vpn for vpn in imported() if vpn.wanted), None)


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
        probe = _probe(vpn) if not isinstance(vpn, OpenVpn) else None
        _write(Imported(name, vpn.kind, vpn.servers, wanted=False, probe=probe))
    except BaseException:
        _forget(name)
        raise


def _make_folder() -> None:
    """The folder of the records, which everyone may read, whatever the umask."""
    for folder in (paths.VPN_DIR.parent, paths.VPN_DIR):
        if not folder.is_dir():
            folder.mkdir(parents=True)
            folder.chmod(0o755)


def _probe(vpn: WireGuard) -> Optional[str]:
    """An address that WireGuard sends through ``vpn``; None if there is no IPv4 one."""
    own = {ipaddress.ip_interface(each).ip for each in vpn.addresses}
    allowed = [ipaddress.ip_network(each) for peer in vpn.peers for each in peer.allowed if ":" not in each]
    if any(ipaddress.ip_address(vpnlink.PROBE) in network for network in allowed):
        return vpnlink.PROBE
    for network in allowed:
        for address in (network.network_address + i for i in range(1 if network.num_addresses > 1 else 0, 3)):
            if address in network and address not in own:
                return str(address)
    return None


def _make(vpn: VpnFile, name: str) -> None:
    _make_folder()
    if not isinstance(vpn, OpenVpn):
        nmvpn.install(name, nmvpn.for_wireguard(name, vpn))
        return
    folder = _folder(name)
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
    import ssl  # slow to load, and only adding a VPN needs it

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


def take_back(name: str) -> None:
    """Undo adding the VPN, even if devices are to go through one of that name: they had none before either."""
    with lock.command_lock("vpn", SETTLE_SECONDS):
        _forget(name)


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


def connect(name: Optional[str], tell: Optional[vpnlog.Tell] = None) -> Optional[str]:
    """Connect the VPN instead of the others made from a file, and keep it so. What may be wrong though it is
    connected. LoginRefused, and it isn't tried again, but the one
    from before is; another SetupError, and it is, while a hotspot runs. ``tell`` gets what happens meanwhile."""
    nmvpn.require_networkmanager()
    vpn = named(name)
    with _at_work(vpn.name):
        with lock.command_lock("vpn"):
            vpn = named(vpn.name)
            _begin(vpn)
        try:
            # without the lock: it may take a minute, and someone may change their mind
            with vpnlog.following(vpn.name, nmvpn.uuid_of(vpn.name), tell):
                nmvpn.up(vpn.name, lambda: _read(vpn.name).connecting)
        except BaseException as exc:  # also Ctrl-C
            _settle(vpn.name, exc)
            raise
        _settle(vpn.name, None)
    if vpn.probe is None:
        return None
    if tell is not None:
        tell(VPN_STEP + "Waiting for the server's answer")
    return _silence(vpn)


def is_connecting(vpn: Imported) -> bool:
    """Whether a command connects it now, not one that was killed. Anyone may ask."""
    return vpn.connecting and lock.is_held(_working(vpn.name))


def _working(name: str) -> Path:
    return paths.RUN_DIR / f"vpn-{nmvpn.uuid_of(name)}.lock"  # not its name: a problem report lists the folder


@contextmanager
def _at_work(name: str) -> Iterator[None]:
    """While a command connects the VPN: the kernel lets go of its file however the command ends. SetupError if
    another does so already."""
    paths.ensure_run_dir()
    deadline = time.monotonic() + 1.0  # the watcher tries it for a moment, too
    while (held := lock.try_hold(_working(name))) is None:
        if time.monotonic() >= deadline:
            raise SetupError(
                f"Another command is connecting the VPN {name}.",
                hints=[f"Or stop it: sudo twinfi vpn disconnect {name}"],
            )
        time.sleep(0.05)
    with held:
        yield


def _abandoned() -> List[Imported]:
    """Those whose command was killed while it connected them."""

    def nobody_is_at_it(name: str) -> bool:
        try:
            held = lock.try_hold(_working(name))
        except FileNotFoundError:
            return True  # not even the folder: the computer was started since
        if held is not None:
            held.close()
        return held is not None

    return [vpn for vpn in imported() if vpn.connecting and nobody_is_at_it(vpn.name)]


def _begin(vpn: Imported) -> None:
    """Note that ``vpn`` is being connected, then stop the others. The caller holds the command lock."""
    wanted = _wanted()
    # the one wanted now, or until another command began to connect one
    back = wanted.name if wanted is not None else next((vpn.back for vpn in imported() if vpn.connecting), None)
    # Not wanted yet: else the watcher would connect it at the same time.
    _write(replace(vpn, wanted=False, connecting=True, back=back))
    try:
        for other in imported():
            if other.name != vpn.name:
                _stop(other)
    except BaseException as exc:
        _note_end(vpn.name, exc)
        raise


def _settle(name: str, failed: Optional[BaseException]) -> None:
    with lock.command_lock("vpn", SETTLE_SECONDS):
        _note_end(name, failed)


def _note_end(name: str, failed: Optional[BaseException]) -> None:
    """Note how connecting ended. Stopped if someone disconnected it meanwhile. The caller holds the command lock."""
    now = next((each for each in imported() if each.name == name), None)
    cut_off = failed is not None and not isinstance(failed, SetupError)  # such as Ctrl-C
    if now is None or not (now.connecting or now.wanted):
        if failed is None or cut_off:
            nmvpn.down(name)
        if not cut_off:
            raise Stopped(f"The VPN {name} was disconnected meanwhile.")
        return
    again = now.back == name
    if not (isinstance(failed, nmvpn.LoginRefused) or (cut_off and not again)):
        _want(now, True)
        return
    # As it was: the hotspot's devices may go through the one from before. Noted first, in case this is cut off too.
    back = _read(now.back) if now.back is not None and not again and _record(now.back).exists() else None
    if back is not None:
        _want(back, True)
    _want(now, False)
    if cut_off:
        nmvpn.down(name)  # NetworkManager goes on without the command
    if back is not None:
        nmvpn.start(back.name)


def _silence(vpn: Imported) -> Optional[str]:
    """A WireGuard VPN is up whether or not its server is there: send something, and see if any answer comes."""
    deadline = time.monotonic() + ANSWER_SECONDS
    while not nmvpn.received(vpn.name):
        if time.monotonic() >= deadline:
            return (
                f"{vpn.name} is on, but its server hasn't answered. If nothing loads: "
                f"sudo twinfi vpn disconnect {vpn.name}"
            )
        _knock(vpn.name, vpn.probe or vpnlink.PROBE)
        time.sleep(0.5)
    return None


def _knock(interface: str, address: str) -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode())
            probe.sendto(b"", (address, 9))  # "discard": what matters is WireGuard's own greeting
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
        for other in imported():
            if other.back == vpn.name and other.name != vpn.name:
                _write(replace(other, back=None))  # nor does it come back when that one can't be connected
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
        self._told = False
        self._next = float("-inf")

    def look(self, now: float) -> Optional[str]:
        """The name of the VPN if it is being connected now."""
        vpn = _wanted()
        if vpn is None or vpn.name != self._name or state_store.interface_exists(vpn.name):
            self._name = vpn.name if vpn is not None else ""
            self._tries, self._told, self._next = 0, False, float("-inf")
        down = vpn is not None and not state_store.interface_exists(vpn.name) and now >= self._next
        if not down and not _abandoned():
            return None
        try:
            with lock.command_lock("vpn", wait_seconds=0.0):  # someone may be disconnecting it
                return self._connect(now)
        except TwinfiError:
            return None  # a command runs: look again next time

    def _connect(self, now: float) -> Optional[str]:
        for vpn in _abandoned():
            # NetworkManager may have connected it nonetheless
            _note_end(vpn.name, None if state_store.interface_exists(vpn.name) else InterruptedError())
        wanted = _wanted()
        if wanted is None or wanted.name != self._name or now < self._next:
            return None  # another one than a moment ago
        if state_store.interface_exists(wanted.name) or nmvpn.uuid_of(wanted.name) in nmvpn.active():
            return None  # on its way
        if not nmvpn.start(wanted.name):
            # nothing was sent, as when this computer is offline: no reason to wait longer each time
            self._next = now + RETRY_SECONDS[0]
            if not self._told:
                logger.warning("NetworkManager doesn't connect the VPN %s", wanted.name)
            self._told = True
            return None
        self._next = now + RETRY_SECONDS[min(self._tries, len(RETRY_SECONDS) - 1)]
        self._tries += 1
        return wanted.name
