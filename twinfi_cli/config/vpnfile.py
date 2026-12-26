"""Reading a VPN's file: OpenVPN's ``.ovpn`` or WireGuard's ``.conf``.

Nothing here touches the disk or the network, so the app uses it too: what is wrong with a file is said
before anyone is asked for a password. Root reads the file again, as :meth:`OpenVpn.text` writes it.

A file someone was sent is not to be trusted. OpenVPN's options and wg-quick's may run any command as root,
so a file with one is refused, and what isn't known here is refused or named, never passed on in silence.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
from dataclasses import dataclass, field, replace
from pathlib import PurePath
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Union

from ..core.errors import UsageError

LARGEST = 1024 * 1024  # bytes, of the file and of each beside it: real ones have a few thousand
# Gives what a file named in the VPN's file holds; OSError if it can't, or if a link beside that file leads there:
# who made the folder may not be who reads it.
Beside = Callable[[str], bytes]

_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.\-]{0,14}\Z")
# What the setting for the hotspot's VPN means otherwise (.validate), the kernel's own, and twinfi's in NetworkManager.
_NO_NAMES = frozenset(
    ("auto", "on", "yes", "off", "no", "none", "null", "all", "default", "lo", ".", "..", "twinfi-hotspot")
)
_NO_ENDS = ("_ap", "_gu", ".json")  # the hotspot's own interfaces (.net.iface), and the records of others
_DOMAIN = re.compile(r"~?[\w.\-]+\Z")
_NOT_ALLOWED = "It would run as root on this computer, so twinfi doesn't take such a file."
_REMOVE = "If you don't need it, remove that line from the file and try again."


@dataclass(frozen=True)
class Login:
    """What someone signs in to the VPN with. Never shown: not even in a traceback."""

    name: str = ""
    password: str = field(default="", repr=False)
    passphrase: str = field(default="", repr=False)  # of a locked key


def decode(data: bytes) -> str:
    """The text in a file; UsageError if it holds something else."""
    if len(data) > LARGEST:
        raise UsageError("That file is too large to be a VPN's.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise UsageError("That isn't a text file, so not a VPN's either.") from None
    if "\0" in text:
        raise UsageError("That isn't a text file, so not a VPN's either.")
    return text


def valid_name(name: str) -> str:
    """``name``, if a VPN can have it: it is its interface's too."""
    low = name.lower()
    if not _NAME.match(name) or low in _NO_NAMES or low.startswith("tailscale") or low.endswith(_NO_ENDS):
        raise UsageError(
            f"A VPN can't be called {name!r}.",
            hints=["Up to 15 letters, digits, dots, - and _, such as home-vpn. Not auto, off, lo or the like."],
        )
    return name


def name_for(file: str) -> str:
    """A name for the VPN in ``file``."""
    stem = re.sub(r"\.(ovpn|conf)$", "", PurePath(file).name, flags=re.IGNORECASE)
    name = re.sub(r"[^A-Za-z0-9_.]+", "-", stem).strip("-.")[:15].rstrip("-.") or "vpn"
    name = re.sub(r"_(ap|gu)$|\.(json)$", lambda end: f"-{end[1] or end[2]}", name, flags=re.IGNORECASE)
    try:
        return valid_name(name)
    except UsageError:
        return valid_name(f"vpn-{name}"[:15])


def read(text: str, beside: Optional[Beside] = None) -> VpnFile:
    """The VPN in ``text``. ``beside`` gives the files it names; without it, there are none to be had.
    UsageError if it isn't one that can be used."""
    if len(text) > LARGEST:
        raise UsageError("That file is too large to be a VPN's.")
    if "\0" in text:
        raise UsageError("That isn't a text file, so not a VPN's either.")
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if any(line.partition("#")[0].strip().lower() == "[interface]" for line in lines):
        return _WireGuardReader().read(lines)
    first = {line.split()[0].lstrip("-") for line in lines if line.split()}
    if not first & {"remote", "client", "tls-client", "dev", "<connection>", "server", "ca", "<ca>"}:
        raise UsageError(
            "That is neither an OpenVPN nor a WireGuard file.",
            hints=["Get one from your VPN: often under Manual setup, OpenVPN (.ovpn) or WireGuard (.conf)."],
        )
    return _OpenVpnReader(beside).read(lines)


# ── OpenVPN ───────────────────────────────────────────────────────────────────


def _set(options: str) -> FrozenSet[str]:
    return frozenset(options.split())


_PAST_BY_SIX = "This computer's own IPv6 connections go past this VPN. The hotspot's devices have none meanwhile."
# Options that run a program, or load one.
_COMMANDS = _set(
    "up down route-up route-pre-down ipchange tls-verify auth-user-pass-verify client-connect client-disconnect "
    "client-crresponse learn-address plugin tls-crypt-v2-verify iproute dns-updown"
)
# Scripts that only set the VPN's DNS servers, in the files of many providers. NetworkManager does it itself.
_DNS_SCRIPTS = ("update-resolv-conf", "update-resolv-conf.sh", "update-systemd-resolved")
_WITH_SCRIPTS = frozenset(("script-security", "up-restart", "up-delay", "down-pre"))
# Options that name a file, which may stand in the VPN's file itself instead.
_FILES = ("ca", "cert", "key", "extra-certs", "crl-verify", "pkcs12", "secret", "tls-auth", "tls-crypt", "tls-crypt-v2")
_WITH_DIRECTION = ("tls-auth", "secret")
_SMART_CARD = ("pkcs11-id", "pkcs11-providers", "pkcs11-id-management", "cryptoapicert")
# What NetworkManager's plugin understands (its properties/import-export.c).
_UNDERSTOOD = _set(
    "allow-compression allow-pull-fqdn auth auth-nocache ncp-disable auth-user-pass cipher client comp-lzo compress "
    "connect-timeout data-ciphers data-ciphers-fallback dev dev-type float fragment group http-proxy "
    "http-proxy-retry ifconfig keepalive keysize key-direction max-routes mssfix mtu-disc nobind ns-cert-type "
    "persist-key persist-tun ping ping-exit ping-restart port proto push-peer-info remote remote-cert-tls "
    "remote-random remote-random-hostname reneg-sec route rport server-poll-timeout socks-proxy socks-proxy-retry "
    "tls-cipher tls-client tls-remote tls-version-min tls-version-max topology tun-ipv6 tun-mtu user "
    "verify-x509-name"
)
# What it leaves out, which changes nothing here: how OpenVPN runs and what it says, and what is for Windows.
_NO_MATTER = _set(
    "verb mute mute-replay-warnings pull resolv-retry connect-retry connect-retry-max explicit-exit-notify daemon log "
    "log-append status writepid cd chroot nice auth-retry auth-token setenv setenv-safe ignore-unknown-option "
    "block-outside-dns register-dns route-method route-delay route-metric redirect-gateway tun-mtu-extra "
    "sndbuf rcvbuf fast-io tls-timeout hand-window reneg-bytes reneg-pkts key-method machine-readable-output "
    "suppress-timestamps persist-local-ip persist-remote-ip management management-hold management-query-passwords "
    "ip-win32 windows-driver service win-sys disable-dco dh lport tls-exit ncp-ciphers script-security "
    "providers engine tls-ciphersuites tls-groups syslog txqueuelen replay-window"
)


@dataclass(frozen=True)
class OpenVpn:
    server: str
    options: List[List[str]]  # those for NetworkManager, without the interface, the login and the files
    files: Dict[str, bytes] = field(repr=False)  # option -> what its file holds
    direction: Optional[str]  # of tls-auth and secret
    tap: bool
    asks_login: bool
    login: Login
    locked: bool  # the key has a password
    may_be_locked: bool  # it can't be seen whether it has one
    notes: List[str]

    kind = "openvpn"

    @property
    def servers(self) -> List[str]:
        return [option[1] for option in self.options if option[0] == "remote"]

    @property
    def dns(self) -> List[str]:
        return self._told("DNS", "DNS6")

    @property
    def search(self) -> List[str]:
        """DNS search domains."""
        return self._told("DOMAIN", "DOMAIN-SEARCH")

    def _told(self, *kinds: str) -> List[str]:
        return [option[2] for option in self.options if option[0] == "dhcp-option" and option[1] in kinds]

    def with_login(self, login: Login) -> OpenVpn:
        if any(re.search(r"[\r\n\0]", value) for value in (login.name, login.password, login.passphrase)):
            raise UsageError("A name or a password can't have more than one line.")
        return replace(self, login=login)

    def missing(self) -> List[str]:
        """What someone has to say before this can connect: "name", "password", "passphrase"."""
        wanted = [("name", self.login.name), ("password", self.login.password)] if self.asks_login else []
        if self.locked:
            wanted.append(("passphrase", self.login.passphrase))
        return [what for what, value in wanted if not value]

    def text(self) -> str:
        """All of it in one file, the login too: how the app hands it to root."""
        parts = [_line(["dev-type", "tap" if self.tap else "tun"]), *map(_line, self.options)]
        if self.direction is not None:
            parts.append(_line(["key-direction", self.direction]))
        for option, data in self.files.items():
            inside = base64.encodebytes(data).decode() if option == "pkcs12" else data.decode(errors="replace")
            parts.append(f"<{option}>\n{inside.rstrip()}\n</{option}>")
        if self.asks_login:
            signed = f"<auth-user-pass>\n{self.login.name}\n{self.login.password}\n</auth-user-pass>"
            parts.append(signed if self.login.name or self.login.password else "auth-user-pass")
        if self.login.passphrase:
            parts.append(f"<askpass>\n{self.login.passphrase}\n</askpass>")
        return "\n".join(parts) + "\n"

    def placed(self, interface: str, where: Mapping[str, str]) -> str:
        """For NetworkManager to read: with ``interface``, its files at ``where``, and without the login."""
        parts = [["dev", interface], ["dev-type", "tap" if self.tap else "tun"], *self.options]
        parts = [part for part in parts if part[0] != "dhcp-option"]  # it says nothing, but leaves them out
        if self.asks_login:
            parts.append(["auth-user-pass"])
        for option in self.files:
            turn = [self.direction] if self.direction is not None and option in _WITH_DIRECTION else []
            parts.append([option, where[option], *turn])
        return "".join(f"{_line(part)}\n" for part in parts)


def words(line: str) -> List[str]:
    """``line`` as OpenVPN splits it. ValueError if a quote has no end."""
    found: List[str] = []
    word: Optional[str] = None
    quote, i = "", 0
    while i < len(line):
        char = line[i]
        if char == "\\" and quote != "'":
            i += 1
            word = (word or "") + line[i : i + 1]
        elif quote:
            if char == quote:
                quote = ""
            else:
                word = (word or "") + char
        elif char in "\"'":
            quote, word = char, word or ""
        elif char.isspace():
            if word is not None:
                found.append(word)
            word = None
        elif char in "#;" and word is None:
            break
        else:
            word = (word or "") + char
        i += 1
    if quote:
        raise ValueError("a quote without an end")
    return found if word is None else [*found, word]


def quoted(word: str) -> str:
    if re.fullmatch(r"[^\s\"'\\#;]+", word):
        return word
    return '"' + word.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _line(parts: Sequence[str]) -> str:
    return " ".join(map(quoted, parts))


class _OpenVpnReader:
    def __init__(self, beside: Optional[Beside]) -> None:
        self.beside = beside
        self.options: List[List[str]] = []
        self.files: Dict[str, bytes] = {}
        self.direction: Optional[str] = None
        self.device = ""
        self.device_type: Optional[str] = None
        self.asks_login = False
        self.login = Login()
        self.dns_script = False
        self.no_six = False  # it is to block IPv6
        self.left_out: List[str] = []
        self.port: List[str] = []  # for the servers in a <connection> that don't say theirs
        self.without_port: List[List[str]] = []

    def read(self, lines: Sequence[str]) -> OpenVpn:
        at = 0
        while at < len(lines):
            block = re.fullmatch(r"<([^/<>\s]+)>", lines[at].strip())
            if block is None:
                self._option(at + 1, self._split(at + 1, lines[at]))
                at += 1
                continue
            tag = block.group(1)
            end = next((i for i in range(at + 1, len(lines)) if lines[i].strip() == f"</{tag}>"), None)
            if end is None:
                raise UsageError(f"The file is cut off: <{tag}> in line {at + 1} has no end.")
            self._block(tag, at + 1, lines[at + 1 : end])
            at = end + 1
        return self._whole()

    def _whole(self) -> OpenVpn:
        servers = [option[1] for option in self.options if option[0] == "remote" and len(option) > 1]
        if not servers:
            raise UsageError("The file names no server to connect to (remote).")
        for remote in self.without_port:
            remote[2:2] = self.port or ["1194"]  # wherever in the file it stands
        kind = self.device_type or self.device
        key = self.files.get("key", b"")
        notes = []
        if self.dns_script:
            notes.append("Left out the script that sets the VPN's DNS servers: NetworkManager sets them itself.")
        if self.no_six:
            notes.append(f"NetworkManager can't block IPv6, as this file asks. {_PAST_BY_SIX}")
        if self.left_out:
            names = ", ".join(dict.fromkeys(self.left_out))
            notes.append(f"NetworkManager can't do everything this file asks for. Left out: {names}.")
        return OpenVpn(
            server=servers[0],
            options=self.options,
            files=self.files,
            direction=self.direction,
            tap=kind.startswith("tap"),
            asks_login=self.asks_login,
            login=self.login,
            locked=b"BEGIN ENCRYPTED PRIVATE KEY" in key or b"Proc-Type: 4,ENCRYPTED" in key,
            may_be_locked="pkcs12" in self.files,
            notes=notes,
        )

    @staticmethod
    def _split(number: int, line: str) -> List[str]:
        try:
            return words(line)
        except ValueError:
            raise UsageError(f"The file is damaged: a quote in line {number} has no end.") from None

    def _option(self, number: int, option: List[str]) -> None:
        if not option:
            return
        name, values = option[0].removeprefix("--"), option[1:]
        if name in _COMMANDS:
            self._command(number, name, values)
        elif name == "setenv" and values[:1] == ["opt"]:
            self._option(number, values[1:])  # what a program that doesn't know the option is to skip
        elif name in _FILES:
            self._file(name, values)
        elif name == "dhcp-option":
            self._dns(values)
        elif name in _WITH_SCRIPTS or self._is_ours(name, values):
            pass  # nothing without the scripts
        else:
            self._refuse_impossible(name, values)
            if name in ("port", "rport"):
                self.port = values[:1]
            if name in _UNDERSTOOD:
                self.options.append([name, *values])
            elif name not in _NO_MATTER:
                self.left_out.append(name)

    def _dns(self, values: List[str]) -> None:
        """What the VPN's DNS servers are. The others are for Windows."""
        kind, value = values[0].upper() if values else "", "".join(values[1:2])
        if (kind in ("DNS", "DNS6") and _is_ip(value)) or (
            kind in ("DOMAIN", "DOMAIN-SEARCH") and _DOMAIN.match(value) is not None
        ):
            self.options.append(["dhcp-option", kind, value])

    def _is_ours(self, name: str, values: List[str]) -> bool:
        """Note what twinfi says to NetworkManager its own way: the interface and the login."""
        value = "".join(values[:1])
        if name == "auth-user-pass":
            self.asks_login = True
            self._sign_in(self._lines_beside(values))
        elif name == "askpass":
            self._unlock(self._lines_beside(values))
        elif name == "dev":
            self.device = value
        elif name == "dev-type":
            self.device_type = value
        elif name == "block-ipv6":
            self.no_six = True
        elif name == "key-direction":
            self.direction = value or None
        else:
            return False
        return True

    def _command(self, number: int, name: str, values: Sequence[str]) -> None:
        program = PurePath(values[0]).name if len(values) == 1 else ""
        if name in ("up", "down") and program in _DNS_SCRIPTS:
            self.dns_script = True
            return
        raise UsageError(f"The file runs a command ({name}, in line {number}). {_NOT_ALLOWED}", hints=[_REMOVE])

    @staticmethod
    def _refuse_impossible(name: str, values: Sequence[str]) -> None:
        if name == "static-challenge":
            raise UsageError(
                "This VPN asks for a code that changes each time, so twinfi can't connect it by itself.",
                hints=["Connect it with its own program, then: sudo twinfi vpn on"],
            )
        if name == "http-proxy-user-pass" or (name in ("http-proxy", "socks-proxy") and len(values) > 2):
            # not left to NetworkManager: it would open any file that is named here, as root, and send what it says
            raise UsageError("This VPN is reached by way of a proxy with a login, which twinfi can't use.")
        if name in _SMART_CARD:
            raise UsageError(f"This VPN's key is on a smart card or in Windows ({name}): twinfi can't use it.")
        if name == "config":
            raise UsageError("The file takes in another file (config): import one that has everything in it.")
        if name == "server" or (name == "mode" and values[:1] == ["server"]):
            raise UsageError("That is the file of a VPN's server. Import the one for its clients.")

    def _block(self, tag: str, number: int, inside: Sequence[str]) -> None:
        if tag == "connection":
            self._connection(number, inside)
        elif tag == "auth-user-pass":
            self.asks_login = True
            self._sign_in(inside)
        elif tag == "askpass":
            self._unlock(inside)
        elif tag == "pkcs12":
            try:
                self._keep(tag, base64.b64decode("".join("".join(inside).split()), validate=True), "<pkcs12>")
            except binascii.Error:
                raise UsageError("The file is damaged: <pkcs12> can't be read.") from None
        elif tag in _FILES:
            text = "\n".join(inside).strip()
            self._keep(tag, f"{text}\n".encode() if text else b"", f"<{tag}>")
        else:
            raise UsageError(f"The file has a part twinfi doesn't know: <{tag}>, in line {number}.")

    def _connection(self, number: int, inside: Sequence[str]) -> None:
        """One of several servers. NetworkManager takes only the short way to write it."""
        said: Dict[str, List[str]] = {}
        for i, line in enumerate(inside, number + 1):
            option = self._split(i, line)
            if option and option[0] in ("remote", "port", "rport", "proto"):
                said[option[0].replace("rport", "port")] = option[1:]
            else:
                self._option(i, option)
        remote = said.get("remote", [])
        if remote:
            port = remote[1:2] or said.get("port", [])[:1]
            proto = remote[2:3] or said.get("proto", [])[:1]
            server = ["remote", remote[0], *port, *proto]
            self.options.append(server)
            if proto and not port:
                self.without_port.append(server)

    def _file(self, option: str, values: List[str]) -> None:
        if not values:
            raise UsageError(f"The file is damaged: {option} names no file.")
        if option in _WITH_DIRECTION and len(values) > 1:
            self.direction = values[1]
        if values[0] == "[inline]":
            return  # it follows
        name = values[0]
        if self.beside is None:
            raise UsageError(
                f"This VPN's certificates or keys are in files of their own ({name}).",
                hints=["Put them in one folder with the VPN's file, and import that: sudo twinfi vpn import FILE"],
            )
        try:
            data = self.beside(name)
        except OSError as exc:
            why = "isn't there" if isinstance(exc, FileNotFoundError) else f"can't be read: {exc.strerror or exc}"
            raise UsageError(
                f"The VPN needs the file {name}, which {why}.", hints=["Put it in the folder of the VPN's file."]
            ) from exc
        self._keep(option, data, name)

    def _keep(self, option: str, data: bytes, name: str) -> None:
        if not data.strip():
            raise UsageError(f"The VPN's {option} is empty ({name}).")
        if len(data) > LARGEST:
            raise UsageError(f"The VPN's {option} is too large ({name}).")
        if option != "pkcs12":
            data = decode(data).replace("\r\n", "\n").strip().encode() + b"\n"
        self.files[option] = data

    def _lines_beside(self, values: Sequence[str]) -> List[str]:
        """The lines of a file with a login, or nothing: then someone is asked for it. The VPN's server gets
        what they say, and it may be a stranger's, so only a file that lies there for that is taken: right beside
        the VPN's own, not hidden, and with nothing else in it. Not /etc/shadow."""
        name = values[0] if values else ""
        if self.beside is None or name != PurePath(name).name or name.startswith((".", "[")):
            return []
        try:
            lines = decode(self.beside(name)).splitlines()
        except (OSError, UsageError):
            return []
        return lines if len([line for line in lines if line.strip()]) <= 2 else []

    def _sign_in(self, lines: Sequence[str]) -> None:
        if lines:
            password = lines[1] if len(lines) > 1 else ""
            self.login = replace(self.login, name=lines[0].strip(), password=password)

    def _unlock(self, lines: Sequence[str]) -> None:
        if lines:
            self.login = replace(self.login, passphrase=lines[0])


# ── WireGuard ─────────────────────────────────────────────────────────────────

_WG_COMMANDS = ("preup", "postup", "predown", "postdown")
_AMNEZIA = re.compile(r"(?:jc|jmin|jmax|s[1-4]|h[1-4]|i[1-5])\Z")
_WHOLE = ({"0.0.0.0/0"}, {"0.0.0.0/1", "128.0.0.0/1"})
_WHOLE_SIX = ({"::/0"}, {"::/1", "8000::/1"})


@dataclass(frozen=True)
class Peer:
    key: str
    shared: Optional[str] = field(default=None, repr=False)
    allowed: List[str] = field(default_factory=list)
    endpoint: Optional[str] = None
    keepalive: Optional[int] = None


@dataclass(frozen=True)
class WireGuard:
    server: str
    key: str = field(repr=False)
    addresses: List[str]
    dns: List[str]
    search: List[str]  # DNS search domains
    mtu: Optional[int]
    port: Optional[int]
    mark: Optional[int]
    table: Optional[str]  # "off", or a routing table's number
    peers: List[Peer]
    notes: List[str]

    kind = "wireguard"

    @property
    def servers(self) -> List[str]:
        return [peer.endpoint.rpartition(":")[0].strip("[]") for peer in self.peers if peer.endpoint]

    def missing(self) -> List[str]:
        return []

    def text(self) -> str:
        lines = ["[Interface]", f"PrivateKey = {self.key}", *(f"Address = {each}" for each in self.addresses)]
        lines += [f"DNS = {each}" for each in [*self.dns, *self.search]]
        for name, value in (("MTU", self.mtu), ("ListenPort", self.port), ("FwMark", self.mark), ("Table", self.table)):
            lines += [f"{name} = {value}"] if value is not None else []
        for peer in self.peers:
            lines += ["", "[Peer]", f"PublicKey = {peer.key}"]
            lines += [f"PresharedKey = {peer.shared}"] if peer.shared else []
            lines += [f"AllowedIPs = {', '.join(peer.allowed)}"] if peer.allowed else []
            lines += [f"Endpoint = {peer.endpoint}"] if peer.endpoint else []
            lines += [f"PersistentKeepalive = {peer.keepalive}"] if peer.keepalive is not None else []
        return "\n".join(lines) + "\n"


VpnFile = Union[OpenVpn, WireGuard]


class _WireGuardReader:
    """The lines wg-quick reads: each says ``Key = value``, in a section."""

    INTERFACE = ("privatekey", "address", "dns", "mtu", "listenport", "fwmark", "table", "saveconfig")
    PEER = ("publickey", "presharedkey", "allowedips", "endpoint", "persistentkeepalive")

    def read(self, lines: Sequence[str]) -> WireGuard:
        interface: Dict[str, List[str]] = {}
        peers: List[Dict[str, List[str]]] = []
        section: Optional[Dict[str, List[str]]] = None
        for number, raw in enumerate(lines, 1):
            line = raw.partition("#")[0].strip()
            if not line:
                continue
            if line.startswith("["):
                if line.lower() == "[interface]":
                    section = interface
                elif line.lower() == "[peer]":
                    section = {}
                    peers.append(section)
                else:
                    raise UsageError(f"The file has a part twinfi doesn't know: {line}, in line {number}.")
                continue
            name, equals, value = (part.strip() for part in line.partition("="))
            if section is None or not equals:
                raise UsageError(f"The file is damaged: line {number} can't be read.")
            self._check(number, name, self.INTERFACE if section is interface else self.PEER)
            section.setdefault(name.lower(), []).extend(each.strip() for each in value.split(",") if each.strip())
        return self._whole(interface, [self._peer(peer) for peer in peers])

    @staticmethod
    def _check(number: int, name: str, known: Sequence[str]) -> None:
        low = name.lower()
        if low in known:
            return
        if low in _WG_COMMANDS:
            raise UsageError(f"The file runs a command ({name}, in line {number}). {_NOT_ALLOWED}", hints=[_REMOVE])
        if _AMNEZIA.match(low):
            raise UsageError(
                "That is an AmneziaWG file, which NetworkManager can't connect.",
                hints=["Connect it with its own program, then: sudo twinfi vpn on"],
            )
        raise UsageError(f"The file says something twinfi doesn't know: {name}, in line {number}.")

    def _whole(self, said: Dict[str, List[str]], peers: List[Peer]) -> WireGuard:
        if not peers:
            raise UsageError("The file names no server to connect to ([Peer]).")
        if len({peer.key for peer in peers}) < len(peers):
            raise UsageError("The file is damaged: it has the same [Peer] twice.")
        endpoint = next((peer.endpoint for peer in peers if peer.endpoint), None)
        if endpoint is None:
            raise UsageError("The file names no server to connect to (Endpoint).")
        addresses = [str(_address("Address", each)) for each in said.get("address", [])]
        if not addresses:
            raise UsageError("The file has no Address for this computer in the VPN.")
        dns = said.get("dns", [])
        servers = [each for each in dns if _is_ip(each)]
        table = self._one(said, "table", "")
        return WireGuard(
            server=endpoint.rpartition(":")[0].strip("[]"),
            key=_key("PrivateKey", self._one(said, "privatekey", "")),
            addresses=addresses,
            dns=servers,
            search=[each for each in dns if each not in servers and _DOMAIN.match(each)],
            mtu=_number("MTU", self._one(said, "mtu"), 576, 65535),
            port=_number("ListenPort", self._one(said, "listenport"), 0, 65535),
            mark=None
            if self._one(said, "fwmark") == "off"
            else _number("FwMark", self._one(said, "fwmark"), 0, 2**32 - 1),
            table=self._table(table),
            peers=peers,
            notes=self._notes(addresses, peers),
        )

    @staticmethod
    def _table(said: Optional[str]) -> Optional[str]:
        if not said or said == "auto":
            return None
        return "off" if said == "off" else str(_number("Table", said, 1, 2**32 - 1))

    @staticmethod
    def _notes(addresses: Sequence[str], peers: Sequence[Peer]) -> List[str]:
        if all(":" in address for address in addresses):
            return ["This VPN has no IPv4 address for this computer, so the hotspot's devices can't use it."]
        allowed = {each for peer in peers for each in peer.allowed}
        if any(whole <= allowed for whole in _WHOLE):
            six = any(":" in address for address in addresses) and any(each <= allowed for each in _WHOLE_SIX)
            return [] if six else [_PAST_BY_SIX]
        return ["This VPN takes only some addresses (AllowedIPs): the hotspot's devices reach nothing else through it."]

    @staticmethod
    def _one(said: Mapping[str, Sequence[str]], name: str, default: Optional[str] = None) -> Optional[str]:
        return said[name][-1] if said.get(name) else default

    def _peer(self, said: Mapping[str, List[str]]) -> Peer:
        shared = self._one(said, "presharedkey")
        endpoint = self._one(said, "endpoint")
        if endpoint is not None and not _is_endpoint(endpoint):
            raise UsageError(f"The file is damaged: the Endpoint {endpoint} can't be, as it needs a name and a port.")
        keepalive = self._one(said, "persistentkeepalive")
        return Peer(
            key=_key("PublicKey", self._one(said, "publickey", "")),
            shared=_key("PresharedKey", shared) if shared else None,
            allowed=[str(_address("AllowedIPs", each).network) for each in said.get("allowedips", [])],
            endpoint=endpoint,
            keepalive=None if keepalive == "off" else _number("PersistentKeepalive", keepalive, 0, 65535),
        )


def _is_endpoint(value: str) -> bool:
    match = re.fullmatch(r"(?:\[([0-9A-Fa-f:.%\w]+)\]|([^\s:\[\]/]+)):(\d{1,5})", value)
    return match is not None and 0 < int(match.group(3)) < 65536


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _address(name: str, value: str) -> Union[ipaddress.IPv4Interface, ipaddress.IPv6Interface]:
    try:
        return ipaddress.ip_interface(value)
    except ValueError:
        raise UsageError(f"The file is damaged: {name} can't be {value}.") from None


def _key(name: str, value: Optional[str]) -> str:
    try:
        whole = len(base64.b64decode(value or "", validate=True)) == 32
    except (binascii.Error, ValueError):
        whole = False
    if not value or not whole:
        # not shown: it may be most of the real one
        raise UsageError(f"The file is damaged: its {name} is {'not a key' if value else 'missing'}.")
    return value


def _number(name: str, value: Optional[str], least: int, most: int) -> Optional[int]:
    if value is None:
        return None
    try:
        number = int(value, 0)
    except ValueError:
        number = least - 1
    if not least <= number <= most:
        raise UsageError(f"The file is damaged: {name} can't be {value}.")
    return number
