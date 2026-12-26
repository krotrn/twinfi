"""Take out of a text what tells who wrote it, or how to join their network.

Passwords, names, and addresses that are someone's own become ``<password>``, ``<network 1>``,
``<mac 2>``: the same thing gets the same number everywhere, so the text can still be followed.
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Dict, Iterable, List, Tuple

# Names that give no one away, and that a reader needs: twinfi's own words, those this module writes,
# and distributions (often the computer's name).
COMMON = frozenset(
    ("adapter", "address", "key", "mac", "name", "network", "password", "root", "site", "user", "uuid", "vpn")
    + ("apsta", "default", "guest", "guests", "hotspot", "localhost", "twinfi", "twinfi-hotspot", "wi-fi", "wifi")
    + ("arch", "archlinux", "debian", "fedora", "linux", "manjaro", "mint", "pop-os", "ubuntu")
)

_HEX = "[0-9A-Fa-f]"
# Where a word starts: also after an escape in JSON, such as "\\n".
_START = r"(?:(?<!\w)|(?<=\\[bfnrt])|(?<=\\u[0-9a-f]{4}))"
# With an octet before it, it is the id of a DHCP client.
_MAC = (
    rf"{_START}(?<![:-])(?:{_HEX}{{2}}:)?{_HEX}{{2}}(?:(?::{_HEX}{{2}}){{5}}|(?:-{_HEX}{{2}}){{5}})"
    rf"(?![0-9A-Za-z]|[:-]{_HEX})"
)
_ADAPTER = r"(?<![0-9A-Za-z])(?:wlx|enx)[0-9a-f]{6,12}(?![0-9A-Za-z])"  # named after its MAC address, or cut
_UUID = rf"\b{_HEX}{{8}}(?:-{_HEX}{{4}}){{3}}-{_HEX}{{12}}\b"
_KEY = rf"(?<![0-9A-Za-z]){_HEX}{{32,}}(?![0-9A-Za-z])"
_IPV4 = r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\w)"
_IPV6 = (
    rf"(?<![\w:.])(?:{_HEX}{{0,4}}:){{2,7}}"
    rf"(?:\d{{1,3}}(?:\.\d{{1,3}}){{3}}|{_HEX}{{0,4}})(?![\w:])"
)
_HOME = r"(?<=/home/)[^/\s\"':]+"
_FOUND = re.compile(
    f"(?P<mac>{_MAC})|(?P<adapter>{_ADAPTER})|(?P<uuid>{_UUID})|(?P<key>{_KEY})"
    f"|(?P<ipv4>{_IPV4})|(?P<ipv6>{_IPV6})|(?P<home>{_HOME})"
)
# A secret by its label: `psk=…`, `"password": "…"`. Not "Set the password: …", which is a sentence.
_LABELLED = re.compile(
    r"""(?P<label>\b\w*(?:psk|passphrase|password)["']?\s*)(?:(?P<json>:\s*)"(?:[^"\\]|\\.)*"|=(?P<rest>[^\n]+))""",
    re.IGNORECASE,
)
_AS_WRITTEN = re.RegexFlag(0)
_IN_TEXT: Tuple[Tuple[str, str], ...] = (
    ("network", r'"\w*ssid\w*": "((?:[^"\\\n]|\\.)+)"'),  # twinfi's documents
    ("name", r'"hostname": "((?:[^"\\\n]|\\.)+)"'),
    ("network", r"^\s*ssid (\S.*)$"),  # iw
    # An apostrophe in a name doesn't end it: the last one before what follows it does.
    ("network", r"SSID[= ]'(.+?)'(?=$|[\s,;)]*$| \w+=|\) )"),  # wpa_supplicant
    ("network", r'ssid="((?:[^"\\\n]|\\.)+)"'),
    ("network", r"connection '(.+?)'(?=$|[\s,;:.)])(?!s )"),  # NetworkManager
    ("network", r"'(?:ssid|id)' value '(.+)'"),
    ("network", r'wireless network "(.+)"'),
    ("network", r'Wi-Fi Hotspot "(.+)"'),
    ("network", r'audit: .*\bname="([^"\n]+)"'),
    ("name", r"\bkeyid=(\w+)"),  # hostapd, made from a person's name
    ("name", r"DHCPACK\([^)\n]*\) \S+ \S+ (\S+)$"),  # dnsmasq
    ("name", r"provides name: (\S+)"),
    # What twinfi says, also about what isn't in the settings any more.
    ("network", r"(?:Hotspot|Guest network|WiFi connection to|Still connected to) '(.+?)'(?= |$|,)"),
    ("network", r"\bSet (?:guest_)?ssid = (.+) for profile "),
    ("name", r" for profile '(.+)'"),
    ("name", r"is now called (.+)$"),
    ("name", r"(?:^|[\s\"])(\S.*?) has a password of their own"),
    ("name", r"(?:^|[\s\"])(\S.*?)'s password doesn't work any more"),
    ("name", r"(?:Made|Deleted) the group ([^:\n]+)"),
    ("name", r"\d devices? in (.+)$"),
    ("vpn", r"(?:Added|Connecting|Connected|Disconnected|Deleted|doesn't connect) the VPN ([\w.\-]*[\w\-])"),
    ("vpn", r"There is a VPN (\S+) already"),
    ("vpn", r"The VPN ([\w.\-]+) (?:was disconnected meanwhile|isn't up)"),
    ("vpn", r"([^/\s'\"]+)\.ovpn\b"),
    ("vpn", r"(?:such file|Could not read it: [^:\n]*): (?:[^\"\n]*/)?([^/\"\n]+?)(?:\.\w+)?(?=\"|$)"),
    ("vpn", r"doesn't have the VPN (\S+) any more"),
    ("vpn", r"([\w.\-]+) (?:wasn't added from a file|is on, but its server)"),
    ("vpn", r"devices go through ([\w.\-]+)(?= \(profile|\. To send)"),
    ("vpn", r"VPN can\\?'t be called \\?[\"'](.+?)\\?[\"']\.(?=\s|\W|$)"),
    ("vpn", r"(?:Which VPN\? |These were: |Several VPNs are up \()([\w.\-]+(?:, [\w.\-]+)*)"),
    ("vpn", r"network interface (?!wl|en|eth)(\S+) already"),
    ("vpn", r"connecting the VPN ([\w.\-]*[\w\-])"),
    ("vpn", r'vpn(?:-connection)?\[[^"\n]*"([^"\n]+)"[^"\]\n]*\]'),  # NetworkManager, also before 1.38
    ("site", r"Cannot resolve host address: ([^\s:]+)"),  # OpenVPN
    ("site", r"\[([^\]\s]+)\] Peer Connection Initiated"),
    ("site", r"\bCN=([^,/\s\"]+)"),
    ("site", r"(\S+\.\S+) (?:is|isn't|wasn't) blocked"),
)


class Redactor:
    def __init__(self, passwords: Iterable[str] = ()):
        forms = {form for password in passwords if password for form in _written(password)}
        self._passwords = _any_of(forms) if forms else None
        self._names: Dict[str, Tuple[str, str]] = {}  # a way it is written -> its kind, and the name
        self._numbers: Dict[str, List[str]] = {}  # kind -> what has a number, in order

    def add(self, kind: str, *names: str) -> None:
        """Hide these ``names`` as ``<kind N>``, except those that tell nothing."""
        for name in names:
            if name.casefold() in COMMON or not name.strip() or (name.isdecimal() and len(name) < 4):
                continue
            if name not in self._names:
                self._number(kind, _same(name))
                for form in _written(name):
                    self._names[form] = (kind, name)

    def learn(self, text: str) -> None:
        """Hide the names that documents and programs' messages in ``text`` give, too."""
        for kind, pattern in _IN_TEXT:
            for match in re.finditer(pattern, text, re.MULTILINE):
                found = _from_json(match.group(1))
                self.add(kind, *(found.split(", ") if kind == "vpn" else [found]))

    def __call__(self, text: str) -> str:
        if self._passwords is not None:
            text = self._passwords.sub("<password>", text)
        text = _LABELLED.sub(_without_value, text)
        text = _FOUND.sub(self._replaced, text)
        # Short names only as they are written: "Al" isn't every "al".
        for names, flags in (
            ([n for n in self._names if len(n) > 3], re.IGNORECASE),
            ([n for n in self._names if len(n) <= 3], _AS_WRITTEN),
        ):
            if names:
                text = _any_of(names, _START, r"(?!\w)", flags).sub(self._renamed, text)
        return text

    def _number(self, kind: str, what: str) -> str:
        known = self._numbers.setdefault(kind, [])
        if what not in known:
            known.append(what)
        return f"<{kind} {known.index(what) + 1}>"

    def _renamed(self, match: re.Match[str]) -> str:
        written = match.group()
        same = (known for form, known in self._names.items() if form.casefold() == written.casefold())
        kind, name = self._names.get(written) or next(same, ("name", written))
        return self._number(kind, _same(name))

    def _replaced(self, match: re.Match[str]) -> str:
        found = match.group()
        kind = match.lastgroup
        if kind == "mac":
            plain = re.sub("[:-]", "", found).lower()[-12:]
            return found if plain in ("0" * 12, "f" * 12) else self._number("mac", plain)
        if kind == "adapter":
            return found[:3] + self._number("adapter", found[3:12])
        if kind in ("ipv4", "ipv6"):
            return self._address(found)
        return {"uuid": "<uuid>", "key": "<key>"}.get(kind or "", "<user>")

    def _address(self, found: str) -> str:
        try:
            address = ipaddress.ip_address(found)
        except ValueError:
            return found  # a version number, a time
        if address.is_multicast or address.is_loopback or address.is_unspecified:
            return found
        if isinstance(address, ipaddress.IPv4Address):
            return self._number("address", found) if address.is_global else found
        # The rest of a link-local or private IPv6 address may be made from the MAC address or the computer's id.
        return found if int(address) == int(ipaddress.IPv6Address("fe80::")) else self._number("address", str(address))


def _same(name: str) -> str:
    return name.casefold() if len(name) > 3 else name


def _from_json(text: str) -> str:
    try:
        value: object = json.loads(f'"{text}"')
    except ValueError:
        return text
    return value if isinstance(value, str) else text


def _written(value: str) -> List[str]:
    """``value`` as it is, in JSON, and as iw prints it."""
    by_iw = "".join(chr(b) if 32 <= b < 127 and b != 92 else f"\\x{b:02x}" for b in value.encode(errors="replace"))
    in_json = [json.dumps(value, ensure_ascii=plain)[1:-1] for plain in (True, False)]
    return list(dict.fromkeys([value, *in_json, by_iw]))


def _any_of(
    values: Iterable[str], before: str = "", after: str = "", flags: re.RegexFlag = _AS_WRITTEN
) -> re.Pattern[str]:
    longest_first = sorted(values, key=len, reverse=True)
    return re.compile(f"{before}(?:{'|'.join(map(re.escape, longest_first))}){after}", flags)


def _without_value(match: re.Match[str]) -> str:
    if match["json"] is not None:
        return f'{match["label"]}{match["json"]}"<password>"'
    return f"{match['label']}=<password>"
