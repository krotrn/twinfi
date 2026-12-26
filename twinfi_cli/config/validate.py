"""Validation for every user-supplied value that ends up in a config file or command."""

from __future__ import annotations

import re
import secrets
import string
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple, Union

from ..core.errors import UsageError
from . import sites, window

_IFACE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,15}$")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_TRUE, _FALSE = ("yes", "true", "on", "1"), ("no", "false", "off", "0")
# "auto": 5 GHz where the card may host a hotspot there, else 2.4 GHz.
BANDS = ("auto", "bg", "a")
_BAND_NAMES = {"bg": "2.4 GHz", "a": "5 GHz"}
# "auto" picks the best method; the rest name a strategy (see net.strategies).
METHODS = ("auto", "hostapd", "nmcli", "p2p", "nmcli-single")
# "auto": fast settings where they are proven to work; "wide": always try them; "20": never.
WIDTHS = ("auto", "wide", "20")
# Shells ``twinfi completion`` writes a script for.
SHELLS = ("bash", "zsh", "fish")
# "auto": WPA2 and WPA3 where the hotspot can offer both; "wpa2": WPA2 only.
SECURITY = ("auto", "wpa2")
# Whether Android devices are told the connection is metered, so they save data.
# "auto": when the computer's own connection is metered, as NetworkManager judges it.
METERED = ("auto", "yes", "no")
# What data_cap counts: "session", since the hotspot started; "daily", since midnight.
DATA_CAP_PERIODS = ("session", "daily")
TOTAL_CAP_ACTIONS = ("slow", "stop")
TOTAL_CAP_WARN = 0.8  # the share of total_cap at which the watcher and the app say so
# The longest guest pass, in minutes: 30 days.
PASS_MAX_MINUTES = 30 * 24 * 60
_PASS_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?$")
# The longest name you can give a device.
DEVICE_NAME_MAX = 40
# The longest idle_stop, in minutes: a day.
IDLE_STOP_MAX = 24 * 60
# The largest data_cap, in MB: a terabyte.
DATA_CAP_MAX = 1_000_000
_DATA_CAP_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(mb|gb|tb)?$")
_MB_PER = {None: 1, "mb": 1, "gb": 1000, "tb": 1_000_000}


def ssid(value: str) -> str:
    raw = value.encode("utf-8")
    if not 1 <= len(raw) <= 32:
        raise UsageError("SSID must be 1–32 bytes.")
    if any(ch in value for ch in ("\n", "\r", "\0")):
        raise UsageError("SSID cannot contain newlines or NUL characters.")
    return value


def password(value: str) -> str:
    """WPA2-PSK: 8–63 printable ASCII characters, or a 64-hex-digit raw PSK."""
    if _HEX64_RE.match(value):
        return value
    if not 8 <= len(value) <= 63:
        raise UsageError("WPA2 password must be 8–63 characters.")
    if any(not (0x20 <= ord(ch) <= 0x7E) for ch in value):
        raise UsageError("WPA2 password must use printable ASCII characters only.")
    return value


def generate_password(length: int = 16) -> str:
    """Random WPA2 passphrase without look-alike characters, easy to type on a phone."""
    alphabet = "".join(c for c in string.ascii_letters + string.digits if c not in "Il1O0o")
    return "".join(secrets.choice(alphabet) for _ in range(length))


def band(value: str) -> str:
    value = value.strip().lower()
    if value not in BANDS:
        raise UsageError("band must be 'auto', 'bg' (2.4 GHz) or 'a' (5 GHz).")
    return value


def band_name(value: str) -> str:
    """A running hotspot's band ("bg" or "a") in words."""
    return _BAND_NAMES.get(value, "2.4 GHz")


def channel(value: str) -> str:
    value = value.strip()
    if value.lower() == "auto":
        return "auto"
    # isascii: str.isdigit() also accepts "²" and other digits int() rejects.
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 196:
        raise UsageError("channel must be 'auto' or a number between 1 and 196.")
    return str(int(value))


def method(value: str) -> str:
    value = value.strip().lower()
    if value == "nmcli-force":  # name used by apsta <= 0.6
        value = "nmcli-single"
    if value not in METHODS:
        raise UsageError(f"method must be one of: {', '.join(METHODS)}.")
    return value


def width(value: str) -> str:
    value = value.strip().lower()
    if value not in WIDTHS:
        raise UsageError("width must be 'auto', 'wide' (fastest the card can do) or '20' (MHz, most compatible).")
    return value


def security(value: str) -> str:
    value = value.strip().lower()
    if value not in SECURITY:
        raise UsageError("security must be 'auto' (WPA2 and WPA3 where possible) or 'wpa2' (WPA2 only).")
    return value


def interface(value: Optional[str]) -> Optional[str]:
    if value is None or value.lower() in ("", "none", "null", "auto"):
        return None
    if not _IFACE_RE.match(value):
        raise UsageError(f"Invalid interface name: {value!r}")
    return value


def vpn(value: Optional[str]) -> Optional[str]:
    """The VPN devices go through: "auto", its interface's name, or None (off)."""
    if value is None or value.strip().lower() in ("", "none", "null", "off", "no"):
        return None
    name = value.strip()
    if name.lower() in ("auto", "on", "yes"):
        return "auto"
    if not _IFACE_RE.match(name) or name in (".", ".."):
        raise UsageError(f"vpn must be 'auto', 'off' or the name of the VPN's interface, not {value!r}.")
    return name


def flag(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise UsageError(f"Expected yes or no, got {value!r}.")


def mac(value: str) -> str:
    normalized = value.strip().lower().replace("-", ":")
    if not _MAC_RE.match(normalized):
        raise UsageError(f"Invalid MAC address: {value!r}", hints=["Use the form aa:bb:cc:dd:ee:ff"])
    return normalized


def mac_list(value: str) -> Optional[List[str]]:
    """Comma- or space-separated MACs; an empty list means "no allowlist"."""
    macs: List[str] = []
    for item in re.split(r"[,\s]+", value.strip()):
        if item and mac(item) not in macs:
            macs.append(mac(item))
    return macs or None


MAX_KBPS = 10_000_000  # 10 Gbps: more than any WiFi link


def device_name(value: str) -> str:
    """A name you give a device ("Mom's phone"): 1–40 characters, one line."""
    return _name("A device name", value)


def person(value: str) -> str:
    """Who a password is for ("Ana", "TV"), as a device name."""
    return _name("A person's name", value)


def group(value: str) -> str:
    """What a group of devices is called ("Kids"), as a device name."""
    return _name("A group's name", value)


def _name(what: str, value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= DEVICE_NAME_MAX:
        raise UsageError(f"{what} needs 1–{DEVICE_NAME_MAX} characters.")
    if any(not ch.isprintable() for ch in value):
        raise UsageError(f"{what} can't contain line breaks or control characters.")
    return value


def kbps(value: str) -> int:
    text = value.strip()
    if not (text.isascii() and text.isdigit()) or not 0 < int(text) <= MAX_KBPS:
        raise UsageError(f"A speed limit must be a whole number of Kbps from 1 to {MAX_KBPS}, not {value!r}.")
    return int(text)


def limit_map(value: str) -> Optional[Dict[str, int]]:
    """``MAC=KBPS`` pairs separated by commas or spaces; empty means no limits."""
    limits: Dict[str, int] = {}
    for item in re.split(r"[,\s]+", value.strip()):
        if not item:
            continue
        address, sep, speed = item.rpartition("=")
        if not sep:
            raise UsageError(f"Expected MAC=KBPS, got {item!r}.", hints=["For example: aa:bb:cc:dd:ee:ff=8000"])
        limits[mac(address)] = kbps(speed)
    return limits or None


def cap_map(value: str) -> Optional[Dict[str, int]]:
    """``MAC=SIZE`` pairs separated by commas or spaces, each device's own data cap in MB
    (SIZE as data_cap takes it; "off": 0, no cap for that device); empty means none."""
    caps: Dict[str, int] = {}
    # Commas, or spaces before the next MAC=: a size may have one ("1.5 GB").
    for item in (part.strip() for part in re.split(r",|\s+(?=\S+=)", value.strip())):
        if not item:
            continue
        address, sep, size = item.rpartition("=")
        if not sep:
            raise UsageError(f"Expected MAC=SIZE, got {item!r}.", hints=["For example: aa:bb:cc:dd:ee:ff=500MB"])
        caps[mac(address)] = data_cap(size) or 0
    return caps or None


def downtime_map(value: str) -> Optional[Dict[str, str]]:
    """``MAC=ON-OFF [DAYS]`` entries separated by commas or spaces: when each device has no internet,
    as :mod:`~twinfi_cli.config.window` takes the times and days; empty means none."""
    found: Dict[str, str] = {}
    # The days may have commas and spaces of their own: an entry ends before the next MAC=.
    for item in re.split(r"[,\s]+(?=[^\s,=]+=)", value.strip(", \t\n")):
        if not item:
            continue
        address, sep, when = item.partition("=")
        if not sep:
            raise UsageError(
                f"Expected MAC=ON-OFF, got {item!r}.", hints=["For example: aa:bb:cc:dd:ee:ff=21:00-07:00 mon-fri"]
            )
        found[mac(address)] = downtime(when)
    return found or None


def downtime(value: str) -> str:
    """One device's downtime, "21:00-7:00" or "21:00-07:00 mon-fri", in full."""
    times, _, days = value.strip().partition(" ")
    return str(window.parse(times, days or None))


def _length(value: str) -> int:
    """A length of time in minutes, as :func:`pass_length` takes it; 0 if it isn't one."""
    text = re.sub(r"\s+", "", value.lower())
    if text.isascii() and text.isdigit():
        text += "m"
    match = _PASS_RE.match(text) if text.isascii() else None
    days, hours, mins = (int(part or 0) for part in match.groups()) if match else (0, 0, 0)
    return days * 24 * 60 + hours * 60 + mins


def screen_time(value: str) -> int:
    """How long a device has internet each day, in minutes: "90m", "2h", "1h30m"; a bare number is minutes."""
    minutes = _length(value)
    if not 1 <= minutes < 24 * 60:
        raise UsageError(f"A screen time is from 1 minute to less than a day, such as 45m, 2h or 1h30m, not {value!r}.")
    return minutes


def screen_time_map(value: str) -> Optional[Dict[str, int]]:
    """``MAC=LENGTH`` pairs separated by commas or spaces, each device's minutes of internet a day;
    empty means none."""
    found: Dict[str, int] = {}
    for item in (part.strip() for part in re.split(r",|\s+(?=\S+=)", value.strip())):
        if not item:
            continue
        address, sep, length = item.partition("=")
        if not sep:
            raise UsageError(f"Expected MAC=LENGTH, got {item!r}.", hints=["For example: aa:bb:cc:dd:ee:ff=2h"])
        found[mac(address)] = screen_time(length)
    return found or None


ADDRESS_NUMBERS = (2, 254)  # the last number of a fixed address; .1 is this computer
ADDRESS_DYNAMIC_LAST = 200  # DHCP hands out .10 to .200 (net.subnet.addresses)
_ADDRESS_RE = re.compile(r"^(?:(?:\d{1,3}\.){3}|\.)?(\d{1,3})$")
_FORWARD_RE = re.compile(r"^(\d{1,5})(?:/(tcp|udp))?$")


def address_number(value: str) -> int:
    """The last number of a device's fixed address: "50", ".50" or a whole address ("192.168.42.50").
    Only it is kept: the rest is the hotspot's network, which may differ from start to start."""
    match = _ADDRESS_RE.match(value.strip())
    first, last = ADDRESS_NUMBERS
    if not match or not first <= int(match.group(1)) <= last:
        raise UsageError(f"A fixed address ends in a number from {first} to {last}, such as 50, not {value!r}.")
    return int(match.group(1))


def address_map(value: str) -> Optional[Dict[str, int]]:
    """``MAC=NUMBER`` pairs separated by commas or spaces, each device's address_number; empty means none."""
    found: Dict[str, int] = {}
    for address, number in _pairs(value, "MAC=NUMBER", "aa:bb:cc:dd:ee:ff=50"):
        ending = address_number(number)
        if ending in found.values():
            raise UsageError(f"Two devices can't have the same address (.{ending}).")
        found[mac(address)] = ending
    return found or None


def port(value: str) -> int:
    number = int(value) if value.isascii() and value.isdigit() else 0
    if not 1 <= number <= 65535:
        raise UsageError(f"A port is a number from 1 to 65535, not {value!r}.")
    return number


def forward_map(value: str) -> Optional[Dict[str, str]]:
    """``PORT[/udp]=MAC[/PORT]`` pairs separated by commas or spaces: this computer's port and the device's
    (without one, the same), as {"8080/tcp": "MAC/80"}; empty means none."""
    found: Dict[str, str] = {}
    for outside, inside in _pairs(value, "PORT=MAC/PORT", "8080=aa:bb:cc:dd:ee:ff/80"):
        match = _FORWARD_RE.match(outside.lower())
        if not match:
            raise UsageError(f"Expected a port such as 8080 or 5060/udp, got {outside!r}.")
        address, _, to_port = inside.partition("/")
        number = port(match.group(1))
        key = f"{number}/{match.group(2) or 'tcp'}"
        if key in found:
            raise UsageError(f"Port {key} can lead to one device only.")
        found[key] = f"{mac(address)}/{port(to_port) if to_port else number}"
    return found or None


def site_list(value: str) -> Optional[List[str]]:
    """Sites and services, comma- or space-separated; none means nothing is blocked."""
    found: List[str] = []
    for item in re.split(r"[,\s]+", value.strip()):
        if item and sites.site(item) not in found:
            found.append(sites.site(item))
    return found or None


def client_site_map(value: str) -> Optional[Dict[str, List[str]]]:
    """``MAC=SITE+SITE, ...``: the sites blocked for a device alone."""
    found: Dict[str, List[str]] = {}
    for address, said in _pairs(value, "MAC=SITE+SITE", "aa:bb:cc:dd:ee:ff=tiktok+example.com"):
        chosen = site_list(said.replace("+", " "))
        if chosen:
            found[mac(address)] = chosen
    return found or None


def _pairs(value: str, form: str, example: str) -> List[Tuple[str, str]]:
    pairs = []
    for item in re.split(r"[,\s]+", value.strip()):
        if item:
            key, sep, said = item.partition("=")
            if not sep:
                raise UsageError(f"Expected {form}, got {item!r}.", hints=[f"For example: {example}"])
            pairs.append((key, said))
    return pairs


def pass_length(value: str) -> int:
    """How long a guest pass lasts, in minutes: "90m", "3h", "1h30m", "2d"; a bare number is minutes."""
    minutes = _length(value)
    if not 1 <= minutes <= PASS_MAX_MINUTES:
        raise UsageError(f"A guest pass lasts from 1 minute to 30 days, such as 90m, 3h or 2d, not {value!r}.")
    return minutes


def pass_end(value: str) -> str:
    """When a guest pass ends: a time with its time zone, as ISO 8601."""
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise UsageError(
            f"A guest pass ends at a time with its zone, such as 2026-01-02T18:00:00+00:00, not {value!r}."
        )
    return when.isoformat()


def pass_map(value: str) -> Optional[Dict[str, str]]:
    """``MAC=WHEN`` pairs separated by commas or spaces: when each device's guest pass ends."""
    passes: Dict[str, str] = {}
    for item in re.split(r"[,\s]+", value.strip()):
        if not item:
            continue
        address, sep, when = item.partition("=")
        if not sep:
            raise UsageError(f"Expected MAC=WHEN, got {item!r}.", hints=["Easier: sudo twinfi clients guest DEVICE 3h"])
        passes[mac(address)] = pass_end(when)
    return passes or None


def profile_name(value: str) -> str:
    value = value.strip()
    if not _PROFILE_RE.match(value):
        raise UsageError("Profile names may use letters, digits, '.', '_' and '-' (max 32).")
    return value


def metered(value: str) -> str:
    value = value.strip().lower()
    if value not in METERED:
        raise UsageError("metered must be 'auto' (like your own connection), 'yes' or 'no'.")
    return value


def idle_stop(value: str) -> Optional[int]:
    """Minutes with no device connected before the hotspot stops itself; None ("off"): never."""
    value = value.strip().lower()
    if value in _FALSE:
        return None
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= IDLE_STOP_MAX:
        raise UsageError(f"idle_stop must be 'off' or a number of minutes from 1 to {IDLE_STOP_MAX}.")
    return int(value)


def data_cap(value: str) -> Optional[int]:
    """How much each device may use before it is slowed, in MB ("500MB", "2GB", "1.5 GB"; a bare
    number is MB); None ("off"): no cap."""
    return _size(value, "data_cap must be 'off' or a size per device")


def total_cap(value: str) -> Optional[int]:
    """How much all devices may use together, in MB, as :func:`data_cap` takes it; None ("off"): no cap."""
    return _size(value, "total_cap must be 'off' or a size")


def _size(value: str, must: str) -> Optional[int]:
    """``value`` in MB, None if it says "off"; UsageError begins with what it ``must`` be."""
    value = value.strip().lower()
    if value in _FALSE:
        return None
    match = _DATA_CAP_RE.match(value) if value.isascii() else None
    mb = round(float(match.group(1)) * _MB_PER[match.group(2)]) if match else 0
    if not 1 <= mb <= DATA_CAP_MAX:
        raise UsageError(f"{must} from 1MB to 1TB, such as 500MB or 2GB.")
    return mb


def data_cap_period(value: str) -> str:
    value = value.strip().lower()
    if value not in DATA_CAP_PERIODS:
        raise UsageError("data_cap_period must be 'session' (until the hotspot stops) or 'daily' (from midnight).")
    return value


def total_cap_action(value: str) -> str:
    value = value.strip().lower()
    if value not in TOTAL_CAP_ACTIONS:
        raise UsageError("total_cap_action must be 'slow' (every device) or 'stop' (the hotspot).")
    return value


# A profile setting's value, as the validators return it.
Value = Union[str, bool, int, List[str], Dict[str, int], Dict[str, str], Dict[str, List[str]], None]

VALIDATORS: Dict[str, Callable[[str], Value]] = {
    "ssid": ssid,
    "password": password,
    "band": band,
    "channel": channel,
    "method": method,
    "width": width,
    "security": security,
    "metered": metered,
    "interface": interface,
    "hidden": flag,
    "isolate": flag,
    "ipv6": flag,
    "idle_stop": idle_stop,
    "data_cap": data_cap,
    "data_cap_period": data_cap_period,
    "total_cap": total_cap,
    "total_cap_action": total_cap_action,
    "allowed_macs": mac_list,
    "blocked_macs": mac_list,
    "client_limits": limit_map,
    "client_caps": cap_map,
    "paused_macs": mac_list,
    "client_downtime": downtime_map,
    "client_screen_time": screen_time_map,
    "client_addresses": address_map,
    "port_forwards": forward_map,
    "guest_passes": pass_map,
    "block_ads": flag,
    "blocked_sites": site_list,
    "client_blocked_sites": client_site_map,
    "vpn": vpn,
    "vpn_devices": mac_list,
}


# What clearing a setting sets it to; the rest become None.
_UNSET: Dict[str, Value] = {
    "block_ads": False,
    "hidden": False,
    "isolate": False,
    "ipv6": False,
    "band": "auto",
    "channel": "auto",
    "method": "auto",
    "width": "auto",
    "security": "auto",
    "metered": "auto",
    "data_cap_period": "session",
    "total_cap_action": "slow",
}


def problem(key: str, value: str) -> Optional[str]:
    """What is wrong with ``value`` for the profile setting ``key``, in words; None if nothing is."""
    try:
        VALIDATORS[key](value)
    except UsageError as exc:
        return exc.message
    return None


def profile_value(key: str, value: Optional[str]) -> Value:
    if key not in VALIDATORS:
        raise UsageError(f"Unknown profile key: {key}")
    if value is None or (key != "interface" and value.lower() in ("none", "null", "")):
        if key == "ssid":
            raise UsageError("ssid cannot be empty.")
        return _UNSET.get(key)
    return VALIDATORS[key](value)
