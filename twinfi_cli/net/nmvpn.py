"""The VPN connections twinfi made in NetworkManager from a file (.config.vpnfile).

Each is a keyfile only root can read, written here rather than by ``nmcli connection modify``: nmcli takes a
password on its command line, which everyone can see, or in its editor, which drops the spaces around it.
NetworkManager's OpenVPN plugin turns a file's options into its own; those are asked of it, not guessed.

What was tried with a real NetworkManager (1.46) and OpenVPN server: a refused login ends with "No valid
secrets", a silent server with "timed out", and a computer that isn't online with "source connection".
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..config.vpnfile import OpenVpn, WireGuard
from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from .nm import escape, wait_until_available

CONNECT_SECONDS = 45  # how long a VPN may take to connect
GONE_SECONDS = 5.0  # and to be gone when it is disconnected
_OURS = uuid.UUID("5b0f8a52-6e1c-5c53-9d0a-9a4f7a2d7c11")  # any one: what the connections' UUIDs are made from
_WHOLE = ({"0.0.0.0/0"}, {"0.0.0.0/1", "128.0.0.0/1"})
PLUGIN_HINTS = (
    "Install NetworkManager's OpenVPN plugin. Debian, Ubuntu: network-manager-openvpn; "
    "Fedora, openSUSE: NetworkManager-openvpn; Arch: networkmanager-openvpn",
    "On NixOS add pkgs.networkmanager-openvpn to networking.networkmanager.plugins",
)

Sections = Dict[str, List[Tuple[str, str]]]  # a keyfile: section -> its keys and values, as they are written


class LoginRefused(SetupError):
    """The VPN didn't take the name, the password or the key."""


def uuid_of(name: str) -> str:
    return str(uuid.uuid5(_OURS, name))


def keyfile_path(name: str) -> Path:
    return paths.NM_KEYFILE_DIR / f"twinfi-{name}.nmconnection"


def require_networkmanager() -> None:
    if shell.out(["nmcli", "-t", "-f", "RUNNING", "general"]) != "running":
        raise SetupError(
            "A VPN from a file needs NetworkManager, which doesn't run here.",
            hints=["Connect the VPN with its own program, then: sudo twinfi vpn on"],
        )


# ── making the connection ─────────────────────────────────────────────────────


def _render(sections: Sections) -> str:
    return "\n".join(
        "\n".join([f"[{name}]", *(f"{key}={value}" for key, value in lines)]) + "\n" for name, lines in sections.items()
    )


def _parse(keyfile: str) -> Sections:
    found: Sections = {}
    lines: List[Tuple[str, str]] = []
    for line in keyfile.splitlines():
        header = re.fullmatch(r"\[(.+)\]", line)
        if header is not None:
            lines = found.setdefault(header.group(1), [])
        elif "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            lines.append((key, value))
    return found


def _connection(name: str, kind: str) -> List[Tuple[str, str]]:
    # twinfi connects it, while the hotspot runs: NetworkManager does so by itself only for some kinds.
    return [("id", name), ("uuid", uuid_of(name)), ("type", kind), ("autoconnect", "false")]


def for_wireguard(name: str, vpn: WireGuard) -> str:
    """The keyfile of ``vpn``."""
    device = [("private-key", vpn.key)]
    for key, value in (("mtu", vpn.mtu), ("listen-port", vpn.port), ("fwmark", vpn.mark)):
        device += [(key, str(value))] if value is not None else []
    if vpn.table == "off":
        device.append(("peer-routes", "false"))
    sections: Sections = {
        "connection": [*_connection(name, "wireguard"), ("interface-name", name)],
        "wireguard": device,
    }
    for peer in vpn.peers:
        lines = [("endpoint", peer.endpoint)] if peer.endpoint else []
        lines += [("preshared-key", peer.shared), ("preshared-key-flags", "0")] if peer.shared else []
        lines += [("persistent-keepalive", str(peer.keepalive))] if peer.keepalive is not None else []
        lines += [("allowed-ips", "".join(f"{each};" for each in peer.allowed))] if peer.allowed else []
        sections[f"wireguard-peer.{peer.key}"] = lines
    allowed = {each for peer in vpn.peers for each in peer.allowed}
    whole = vpn.table != "off" and any(each <= allowed for each in _WHOLE)
    for family, six in (("ipv4", False), ("ipv6", True)):
        sections[family] = _addresses(vpn, six, whole)
    return _render(sections)


def _addresses(vpn: WireGuard, six: bool, whole: bool) -> List[Tuple[str, str]]:
    own = [each for each in vpn.addresses if (":" in each) is six]
    if not own:
        return [("method", "disabled")]
    lines = [("method", "manual"), *((f"address{i}", each) for i, each in enumerate(own, 1))]
    dns = [each for each in vpn.dns if (":" in each) is six]
    if dns:
        lines.append(("dns", "".join(f"{each};" for each in dns)))
        # All of this computer's traffic goes through it, so its names are asked for there too, as wg-quick has it.
        search = vpn.search or (["~"] if whole else [])
        lines += [("dns-search", "".join(f"{each};" for each in search))] if search else []
        lines += [("dns-priority", "-50")] if whole else []
    if vpn.table not in (None, "off"):
        lines.append(("route-table", str(vpn.table)))
    return lines


def for_openvpn(name: str, vpn: OpenVpn, where: Dict[str, str], folder: Path) -> str:
    """The keyfile of ``vpn``, whose files are at ``where``; ``folder`` is one only root can look into."""
    asked = folder / f"{name}.ovpn"
    fsutil.atomic_write(asked, vpn.placed(name, where), mode=0o600)
    try:
        sections = _parse(_translated(asked))
    finally:
        fsutil.remove(asked)
    if "vpn" not in sections:
        raise SetupError("NetworkManager made nothing of the VPN's file.")
    own = {
        "dev": name,
        "dev-type": "tap" if vpn.tap else "tun",
        "persistent": "true",  # connected again when it drops
        "timeout": str(CONNECT_SECONDS),
    }
    secrets: List[Tuple[str, str]] = []
    if vpn.asks_login:
        own.update({"username": escape(vpn.login.name), "password-flags": "0"})
        secrets.append(("password", escape(vpn.login.password)))
    if vpn.login.passphrase:
        own["cert-pass-flags"] = "0"
        secrets.append(("cert-pass", escape(vpn.login.passphrase)))
    sections["connection"] = _connection(name, "vpn")
    sections["vpn"] = [*((key, value) for key, value in sections["vpn"] if key not in own), *own.items()]
    sections["vpn-secrets"] = secrets
    for family, six in (("ipv4", False), ("ipv6", True)):
        _add_dns(sections.setdefault(family, [("method", "auto")]), vpn, six)
    return _render(sections)


def _add_dns(lines: List[Tuple[str, str]], vpn: OpenVpn, six: bool) -> None:
    """The DNS servers in the file. Those the server names are used too."""
    dns = [each for each in vpn.dns if (":" in each) is six]
    for key, said in (("dns", dns), ("dns-search", vpn.search if dns or not (six or vpn.dns) else [])):
        if said:
            lines[:] = [line for line in lines if line[0] != key] + [(key, "".join(f"{each};" for each in said))]


def _translated(config: Path) -> str:
    """What NetworkManager makes of an OpenVPN file: the keyfile of a connection that is there for a moment."""
    made = shell.run(["nmcli", "connection", "import", "--temporary", "type", "openvpn", "file", str(config)])
    if not made.ok:
        why = re.sub(r"^Error: (failed to import '[^']*': )?", "", made.message())
        if "VPN plugin" in why:
            raise SetupError("NetworkManager can't connect to an OpenVPN here.", hints=PLUGIN_HINTS)
        raise SetupError(f"NetworkManager can't use this file: {why}")
    found = re.search(r"\(([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\)", made.stdout)
    if found is None:
        raise SetupError("NetworkManager made nothing of the VPN's file.")
    try:
        shown = shell.out(["nmcli", "-e", "no", "-g", "UUID,FILENAME", "connection", "show"])
        path = dict(line.split(":", 1) for line in shown.splitlines() if ":" in line).get(found.group(1), "")
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SetupError("What NetworkManager made of the VPN's file can't be read.") from exc
    finally:
        shell.run(["nmcli", "connection", "delete", "uuid", found.group(1)])


def install(name: str, keyfile: str) -> None:
    """Hand the connection to NetworkManager, which keeps it across reboots."""
    path = keyfile_path(name)
    fsutil.atomic_write(path, keyfile, mode=0o600)  # NetworkManager refuses one that others can read
    loaded = shell.run(["nmcli", "connection", "load", str(path)])
    if not loaded.ok or not is_there(name):  # it says so, but ends well, if it can't use the file
        raise SetupError(f"NetworkManager doesn't take the VPN: {loaded.message()}")


def is_there(name: str) -> bool:
    return shell.run(["nmcli", "-g", "connection.uuid", "connection", "show", "uuid", uuid_of(name)]).ok


def remove(name: str) -> None:
    if uuid_of(name) in active():
        down(name)
    shell.run(["nmcli", "connection", "delete", "uuid", uuid_of(name)])
    fsutil.remove(keyfile_path(name))
    if name in _excepted():
        _except_from_unmanaged(_excepted() - {name})


# ── connecting ────────────────────────────────────────────────────────────────


def up(name: str, wanted_still: Callable[[], bool] = lambda: True) -> None:
    """Connect it, and wait until it is. LoginRefused, or a SetupError that says why not."""
    wait = CONNECT_SECONDS + 15
    if _arrives(name, wait):  # NetworkManager refuses to connect one that is on its way already
        return
    if not wanted_still():  # it was on its way, and someone stopped it
        raise SetupError(f"The VPN {name} was disconnected meanwhile.")
    done = _activate(name, wait)
    if not done.ok:
        raise _why(name, done.message())


def _arrives(name: str, seconds: float) -> bool:
    """Whether it is up already, or is within ``seconds`` because it was on its way."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = shell.out(["nmcli", "-g", "GENERAL.STATE", "connection", "show", "uuid", uuid_of(name)])
        if state in ("", "activated"):
            return bool(state)
        time.sleep(0.5)
    return False


def _why(name: str, said: str) -> SetupError:
    said = said.partition("\n")[0].removeprefix("Error: ").removeprefix("Connection activation failed: ")
    low = said.lower()
    if "secrets" in low or "login" in low:
        return LoginRefused("The VPN refused the login. Check the name and the password, and that it is paid for.")
    if "timed out" in low or "already active" in low:
        return SetupError("The VPN's server didn't answer.", hints=["Try again later, or another server of the VPN"])
    if "source connection" in low or "base" in low:
        if not shell.out(["ip", "-4", "route", "show", "default"]):
            return SetupError("This computer isn't online, so the VPN can't be reached.")
        return SetupError(  # systemd-networkd did, for example, as on Ubuntu Server
            "NetworkManager connects OpenVPN only over an internet connection it made itself, and it didn't make "
            "this computer's.",
            hints=["Connect the VPN with OpenVPN's own program, then: sudo twinfi vpn on"],
        )
    if "unknown connection" in low:
        return SetupError(
            f"NetworkManager doesn't have the VPN {name} any more.",
            hints=[f"Delete it, and import its file again: sudo twinfi vpn delete {name}"],
        )
    if "vpn service" in low or "plugin" in low:
        return SetupError(f"NetworkManager couldn't start the VPN: {said}", hints=PLUGIN_HINTS)
    return SetupError(f"NetworkManager couldn't connect the VPN: {said}")


def start(name: str) -> bool:
    """Have it connected, without waiting; False if NetworkManager won't try."""
    return _activate(name, 0).ok


def _activate(name: str, wait: int) -> shell.Result:
    argv = ["nmcli", "--wait", str(wait), "connection", "up", "uuid", uuid_of(name)]
    done = shell.run(argv, timeout=wait + 5)
    if done.ok or "unmanaged" not in done.message():
        return done
    # Ubuntu Server's NetworkManager is told to manage Wi-Fi only, and WireGuard's interface is one of its
    # devices. `nmcli device set managed yes` doesn't overrule that, an exception in its settings does.
    _except_from_unmanaged({*_excepted(), name})
    wait_until_available(name)
    return shell.run(argv, timeout=wait + 5)


NO_DEVICE = "interface-name:=twinfi-none"


def _managed_conf() -> Path:
    return paths.NM_RUNTIME_CONF_DIR / "91-twinfi-vpn.conf"


def _excepted() -> Set[str]:
    try:
        text = _managed_conf().read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    return set(re.findall(r"except:interface-name:([^;\s]+)", text))


def _except_from_unmanaged(names: Set[str]) -> None:
    if names:
        # Of a list with nothing but exceptions NetworkManager manages those alone, so it has to name a device too.
        devices = ";".join([NO_DEVICE, *(f"except:interface-name:{name}" for name in sorted(names))])
        text = f"# Written by twinfi, for its VPNs.\n[keyfile]\nunmanaged-devices+={devices}\n"
        fsutil.atomic_write(_managed_conf(), text, mode=0o644)
    else:
        fsutil.remove(_managed_conf())
    shell.run(["nmcli", "general", "reload", "conf"])


def down(name: str) -> None:
    """Disconnect it, and wait until its interface is gone: NetworkManager says it is done while OpenVPN still
    takes its leave of the server, and what is sent to the interface goes there until then."""
    shell.run(["nmcli", "connection", "down", "uuid", uuid_of(name)])
    deadline = time.monotonic() + GONE_SECONDS
    while (paths.SYSFS_NET / name).exists() and time.monotonic() < deadline:
        time.sleep(0.1)


def active() -> Set[str]:
    """The UUIDs of the connections that are up, or on their way."""
    return set(shell.out(["nmcli", "-g", "UUID", "connection", "show", "--active"]).split())


def received(name: str) -> Optional[int]:
    """Bytes that came in through the VPN ``name``; None if it isn't up."""
    try:
        return int((paths.SYSFS_NET / name / "statistics" / "rx_bytes").read_text())
    except (OSError, ValueError):
        return None
