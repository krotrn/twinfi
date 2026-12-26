"""The configuration document and pure operations on it (no I/O).

Shape on disk (config.json, world-readable)::

    {
      "active_profile": "default",
      "profiles": {"default": {"ssid": ..., "band": ..., "channel": ..., "width": ...,
                               "security": ..., "metered": ..., "method": ..., "interface": ..., "hidden": false,
                               "isolate": false, "ipv6": false, "idle_stop": null, "data_cap": null,
                               "data_cap_period": "session", "total_cap": null, "total_cap_action": "slow",
                               "allowed_macs": null, "blocked_macs": null,
                               "client_limits": null, "client_caps": null, "guest_passes": null,
                               "paused_macs": null, "client_downtime": null,
                               "client_screen_time": null}},
      "device_names": {"aa:bb:cc:dd:ee:ff": "Mom's phone"}
    }

Passwords are stored separately (see :mod:`.store`). Runtime facts such as the
AP interface in use are *not* configuration and live in :mod:`twinfi_cli.state`.
The top-level ``ssid``/``band``/... keys mirror the active profile so simple
readers don't need to understand profiles.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import datetime
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, TypeVar

from ..core.errors import UsageError
from ..schema import Config, Profile, Settings
from . import groups, sites, validate, window

PROFILE_KEYS = (
    "ssid",
    "password",
    "band",
    "channel",
    "width",
    "security",
    "metered",
    "method",
    "interface",
    "hidden",
    "isolate",
    "ipv6",
    "idle_stop",
    "data_cap",
    "data_cap_period",
    "total_cap",
    "total_cap_action",
    "allowed_macs",
    "blocked_macs",
    "client_limits",
    "client_caps",
    "paused_macs",
    "client_downtime",
    "client_screen_time",
    "client_addresses",
    "port_forwards",
    "block_ads",
    "blocked_sites",
    "client_blocked_sites",
    "device_groups",
    "guest_passes",
    "people",
    "guest_ssid",
    "vpn",
    "vpn_devices",
)

DEFAULT_PROFILE: Profile = {
    "ssid": "twinfi-hotspot",
    "password": None,  # generated randomly on first start; never a shared default
    "band": "auto",  # or "bg" (2.4 GHz), "a" (5 GHz)
    # Used when the hotspot isn't tied to the WiFi's channel; "auto" = least crowded nearby.
    "channel": "auto",
    "width": "auto",  # or "wide" (fastest the card can do), "20" (MHz, most compatible)
    "security": "auto",  # WPA2 + WPA3 where the hotspot can offer both; "wpa2": WPA2 only
    # "auto": tell Android devices the connection is metered when this computer's is; or "yes", "no"
    "metered": "auto",
    "method": "auto",  # or force one: hostapd, nmcli, p2p, nmcli-single
    "interface": None,  # auto-detect
    "hidden": False,  # don't broadcast the network name
    "isolate": False,  # keep devices on the hotspot from reaching each other
    "ipv6": False,  # give devices IPv6 too: a unique local prefix, NAT66 to the uplink (hostapd, p2p)
    "idle_stop": None,  # minutes with no device connected before the watcher stops the hotspot; None: never
    "data_cap": None,  # MB each device may use before the watcher slows it; None: no cap
    "data_cap_period": "session",  # data_cap counts since the start; "daily": since midnight
    "total_cap": None,  # MB all devices may use together, in the same period; None: no cap
    "total_cap_action": "slow",  # past total_cap the watcher slows every device; "stop": it stops the hotspot
    "allowed_macs": None,  # None: anyone with the password; else only these devices
    "blocked_macs": None,  # devices kept out even with the password
    "client_limits": None,  # {mac: kbps}: speed limits, upload and download
    "paused_macs": None,  # devices without internet until resumed; they stay connected
    "client_downtime": None,  # {mac: "21:00-07:00 daily"}: when a device has no internet, local time
    "client_screen_time": None,  # {mac: minutes}: how long a device has internet each day
    "client_addresses": None,  # {mac: 50}: the last number of the address a device always gets (hostapd, p2p)
    "port_forwards": None,  # {"8080/tcp": "mac/80"}: this computer's ports that lead to a device (hostapd, p2p)
    "block_ads": False,  # the names on the downloaded ad list don't exist for devices (hostapd, p2p)
    "blocked_sites": None,  # ["example.com", "tiktok"]: nor these, and all under them
    "client_blocked_sites": None,  # {mac: [...]}: the same for one device
    "device_groups": None,  # {"Kids": {...}}: devices that share limits (config/groups.py)
    "client_caps": None,  # {mac: MB}: a device's own data cap instead of data_cap; 0: none for it
    "guest_passes": None,  # {mac: when}: until then the device may join, then it is blocked
    "people": None,  # ["Ana"]: who has a password of their own (hostapd); the passwords: store.load_people
    "guest_ssid": None,  # the guest network's name (hostapd); None: there is none; its password: store.load_guest
    "vpn": None,  # the VPN devices go through, or have no internet: "auto" (the one that is up) or its interface
    "vpn_devices": None,  # the devices that do; None: all
}

# Passwords shipped as defaults by apsta <= 0.6. Anyone in radio range could
# know them, so they are treated as "no password set".
INSECURE_PASSWORDS = frozenset({"changeme123"})

# Keys older versions kept in config.json that are runtime state, not config.
_LEGACY_RUNTIME_KEYS = ("ap_interface", "base_interface", "active_con_name", "start_method")


# Hand-edited files may hold other types, or strings, for any setting: each is
# read into its declared type, and an invalid value gives the default.


def _text(val: object, default: str) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)  # e.g. a numeric network name written without quotes
    return default


def _optional_text(val: object) -> Optional[str]:
    return val if isinstance(val, str) else None


def _flag(val: object) -> bool:
    if isinstance(val, bool):
        return val
    try:
        return validate.flag(str(val))
    except UsageError:
        return False  # hidden, isolate and ipv6 are off unless asked for


def _idle_stop(val: object) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return validate.idle_stop(str(val))
    except UsageError:
        return None


def _data_cap(val: object) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return validate.data_cap(str(val))
    except UsageError:
        return None


def _choice(key: str, val: object, default: str) -> str:
    """band, channel, width, security, metered, data_cap_period, total_cap_action or method."""
    if val is None or val == "":
        return default
    try:
        checked = validate.VALIDATORS[key](str(val))
    except UsageError:
        return default
    return checked if isinstance(checked, str) else default


def _mac_list(val: object) -> Optional[List[str]]:
    if isinstance(val, list):
        val = ",".join(str(v) for v in val)
    try:
        return validate.mac_list(val) if isinstance(val, str) else None
    except UsageError:
        return None


def _limits(val: object) -> Optional[Dict[str, int]]:
    if isinstance(val, dict):
        val = ",".join(f"{mac}={speed}" for mac, speed in val.items())
    try:
        return validate.limit_map(val) if isinstance(val, str) else None
    except UsageError:
        return None


def _downtime(val: object) -> Optional[Dict[str, str]]:
    """MAC -> times, without the entries that aren't valid."""
    if isinstance(val, str):
        try:
            return validate.downtime_map(val)
        except UsageError:
            return None
    found: Dict[str, str] = {}
    for mac, when in val.items() if isinstance(val, dict) else ():
        try:
            found[validate.mac(str(mac))] = validate.downtime(str(when))
        except UsageError:
            continue
    return found or None


T = TypeVar("T")


def _each(val: object, parse: Callable[[str], Optional[Dict[str, T]]]) -> Optional[Dict[str, T]]:
    """A setting's map, as text or an object, as ``parse`` reads "KEY=VALUE" entries; without those
    that aren't valid, or repeat what an earlier one says."""
    entries = val.split(",") if isinstance(val, str) else []
    if isinstance(val, dict):
        entries = [f"{key}={value}" for key, value in val.items()]
    kept: List[str] = []
    for entry in entries:
        try:
            parse(", ".join([*kept, entry]))
        except UsageError:
            continue
        kept.append(entry)
    return parse(", ".join(kept))


def _sites(val: object) -> Optional[List[str]]:
    """The sites in ``val``, without those that aren't valid (or services this version doesn't know)."""
    kept: List[str] = []
    items: List[object] = [*re.split(r"[,\s]+", val)] if isinstance(val, str) else []
    if isinstance(val, list):
        items = val
    for item in items:
        try:
            site = sites.site(str(item))
        except UsageError:
            continue
        if site not in kept:
            kept.append(site)
    return kept or None


def _client_sites(val: object) -> Optional[Dict[str, List[str]]]:
    if isinstance(val, str):
        try:
            return validate.client_site_map(val)
        except UsageError:
            return None
    found: Dict[str, List[str]] = {}
    for key, chosen in val.items() if isinstance(val, dict) else []:
        kept = _sites(chosen)
        try:
            address = validate.mac(str(key))
        except UsageError:
            continue
        if kept:
            found[address] = kept
    return found or None


def _screen_time(val: object) -> Optional[Dict[str, int]]:
    """MAC -> minutes a day, without the entries that aren't valid."""
    if isinstance(val, str):
        try:
            return validate.screen_time_map(val)
        except UsageError:
            return None
    found: Dict[str, int] = {}
    for mac, minutes in val.items() if isinstance(val, dict) else ():
        try:
            found[validate.mac(str(mac))] = validate.screen_time(str(minutes))
        except UsageError:
            continue
    return found or None


def _caps(val: object) -> Optional[Dict[str, int]]:
    if isinstance(val, dict):
        val = ",".join(f"{mac}={size or 'off'}" for mac, size in val.items())
    if not isinstance(val, str):
        return None
    caps: Dict[str, int] = {}
    for item in val.split(","):  # one bad entry doesn't cost the others
        try:
            caps.update(validate.cap_map(item) or {})
        except UsageError:
            continue
    return caps or None


def _passes(val: object) -> Optional[Dict[str, str]]:
    passes: Dict[str, str] = {}
    for mac, when in val.items() if isinstance(val, dict) else ():
        try:
            passes[validate.mac(str(mac))] = validate.pass_end(str(when))
        except UsageError:
            continue
    return passes or None


def _people(val: object) -> Optional[List[str]]:
    people: Dict[str, str] = {}
    names: List[object] = val if isinstance(val, list) else []
    for name in names:
        try:
            person = validate.person(str(name))
        except UsageError:
            continue
        people.setdefault(person.casefold(), person)
    return sorted(people.values(), key=str.casefold) or None


def _vpn(val: object) -> Optional[str]:
    """What isn't valid stands for the VPN that is up: a slip in the file must not send devices past it."""
    if val is None or val is False:
        return None
    try:
        return validate.vpn(str(val))
    except UsageError:
        return "auto"


def _guest_ssid(val: object, ssid: str) -> Optional[str]:
    try:
        return validate.ssid(val) if isinstance(val, str) and val != ssid else None
    except UsageError:
        return None


def _normalize_profile(values: Mapping[str, object]) -> Profile:
    defaults: Mapping[str, object] = DEFAULT_PROFILE

    def raw(key: str) -> object:
        return values.get(key, defaults[key])

    interface = _optional_text(raw("interface"))
    if interface is not None and interface.lower() in ("", "none", "null"):
        interface = None
    password = _optional_text(raw("password"))
    if password in INSECURE_PASSWORDS:
        password = None
    channel = raw("channel")
    if channel == "6" and "method" not in values:
        # apsta <= 0.8 stored "6" as a fallback nobody chose and overrode it with a
        # scan; profiles from then (no "method" key yet) mean "pick for me".
        channel = "auto"
    return {
        "ssid": _text(raw("ssid"), DEFAULT_PROFILE["ssid"]),
        "password": password,
        "band": _choice("band", raw("band"), DEFAULT_PROFILE["band"]),
        "channel": _choice("channel", channel, DEFAULT_PROFILE["channel"]),
        "width": _choice("width", raw("width"), DEFAULT_PROFILE["width"]),
        "security": _choice("security", raw("security"), DEFAULT_PROFILE["security"]),
        "metered": _choice("metered", raw("metered"), DEFAULT_PROFILE["metered"]),
        "method": _choice("method", raw("method"), DEFAULT_PROFILE["method"]),
        "interface": interface,
        "hidden": _flag(raw("hidden")),
        "isolate": _flag(raw("isolate")),
        "ipv6": _flag(raw("ipv6")),
        "idle_stop": _idle_stop(raw("idle_stop")),
        "data_cap": _data_cap(raw("data_cap")),
        "data_cap_period": _choice("data_cap_period", raw("data_cap_period"), DEFAULT_PROFILE["data_cap_period"]),
        "total_cap": _data_cap(raw("total_cap")),
        "total_cap_action": _choice("total_cap_action", raw("total_cap_action"), DEFAULT_PROFILE["total_cap_action"]),
        "allowed_macs": _mac_list(raw("allowed_macs")),
        "blocked_macs": _mac_list(raw("blocked_macs")),
        "client_limits": _limits(raw("client_limits")),
        "client_caps": _caps(raw("client_caps")),
        "paused_macs": _mac_list(raw("paused_macs")),
        "client_downtime": _downtime(raw("client_downtime")),
        "client_screen_time": _screen_time(raw("client_screen_time")),
        "client_addresses": _each(raw("client_addresses"), validate.address_map),
        "port_forwards": _each(raw("port_forwards"), validate.forward_map),
        "block_ads": _flag(raw("block_ads")),
        "blocked_sites": _sites(raw("blocked_sites")),
        "client_blocked_sites": _client_sites(raw("client_blocked_sites")),
        "device_groups": groups.read(raw("device_groups")),
        "guest_passes": _passes(raw("guest_passes")),
        "people": _people(raw("people")),
        "guest_ssid": _guest_ssid(raw("guest_ssid"), _text(raw("ssid"), DEFAULT_PROFILE["ssid"])),
        "vpn": _vpn(raw("vpn")),
        "vpn_devices": _mac_list(raw("vpn_devices")),  # one that isn't valid: all, for the same reason
    }


def normalize(raw: Optional[Mapping[str, object]]) -> Config:
    """Return a complete, canonical config from whatever was on disk."""
    raw = raw if isinstance(raw, Mapping) else {}
    stored = raw.get("profiles")
    profiles_in: Mapping[object, object] = stored if isinstance(stored, dict) and stored else {}
    if not profiles_in:
        # Pre-profile configs kept the values at the top level.
        profiles_in = {"default": {k: raw[k] for k in PROFILE_KEYS if k in raw}}

    profiles: Dict[str, Profile] = {}
    for name, values in profiles_in.items():
        if isinstance(name, str) and name.strip():
            profiles[name.strip()] = _normalize_profile(values if isinstance(values, dict) else {})
    if not profiles:
        profiles["default"] = _normalize_profile({})

    active = raw.get("active_profile")
    if not isinstance(active, str) or active not in profiles:
        active = "default" if "default" in profiles else sorted(profiles)[0]

    return {
        "active_profile": active,
        "profiles": profiles,
        "device_names": _device_names(raw.get("device_names")),
        **profiles[active],
    }


def _device_names(val: object) -> Dict[str, str]:
    """MAC -> name, without the entries that aren't valid."""
    names: Dict[str, str] = {}
    for mac, name in val.items() if isinstance(val, dict) else ():
        try:
            names[validate.mac(str(mac))] = validate.device_name(str(name))
        except UsageError:
            continue
    return names


def set_device_name(config: Config, mac: str, name: Optional[str]) -> bool:
    """Name the device ``mac`` (None: forget its name), in every profile; True if that changed it."""
    mac = validate.mac(mac)
    names = config["device_names"]
    name = validate.device_name(name) if name is not None else None
    if names.get(mac) == name:
        return False
    if name is None:
        del names[mac]
    else:
        names[mac] = name
    return True


def had_legacy_runtime_keys(raw: Mapping[str, object]) -> bool:
    return any(raw.get(k) is not None for k in _LEGACY_RUNTIME_KEYS)


def settings_of(profile: Settings) -> Settings:
    """A profile's settings without its password (``config --json``, ``status --json``)."""
    return {
        "ssid": profile["ssid"],
        "band": profile["band"],
        "channel": profile["channel"],
        "width": profile["width"],
        "security": profile["security"],
        "metered": profile["metered"],
        "method": profile["method"],
        "interface": profile["interface"],
        "hidden": profile["hidden"],
        "isolate": profile["isolate"],
        "ipv6": profile["ipv6"],
        "idle_stop": profile["idle_stop"],
        "data_cap": profile["data_cap"],
        "data_cap_period": profile["data_cap_period"],
        "total_cap": profile["total_cap"],
        "total_cap_action": profile["total_cap_action"],
        "allowed_macs": profile["allowed_macs"],
        "blocked_macs": profile["blocked_macs"],
        "client_limits": profile["client_limits"],
        "client_caps": profile["client_caps"],
        "paused_macs": profile["paused_macs"],
        "client_downtime": profile["client_downtime"],
        "client_screen_time": profile["client_screen_time"],
        "client_addresses": profile["client_addresses"],
        "port_forwards": profile["port_forwards"],
        "block_ads": profile["block_ads"],
        "blocked_sites": profile["blocked_sites"],
        "client_blocked_sites": profile["client_blocked_sites"],
        "device_groups": profile["device_groups"],
        "guest_passes": profile["guest_passes"],
        "people": profile["people"],
        "guest_ssid": profile["guest_ssid"],
        "vpn": profile["vpn"],
        "vpn_devices": profile["vpn_devices"],
    }


def profile_names(config: Config) -> List[str]:
    return sorted(config["profiles"])


def active_name(config: Config) -> str:
    return config["active_profile"]


def active_profile(config: Config) -> Profile:
    return config["profiles"][config["active_profile"]].copy()


def _resync(config: Config) -> Config:
    """Normalize ``config`` in place (callers hold on to it); every key is always present."""
    config.update(normalize(config))
    return config


def profile_or_active(config: Config, name: Optional[str]) -> Settings:
    """The settings of profile ``name``; the active profile's if there is no such profile."""
    return config["profiles"].get(name or "") or config


def use_profile(config: Config, name: str) -> None:
    if name not in config["profiles"]:
        raise UsageError(f"Profile not found: {name}", hints=["List profiles with: twinfi profile list"])
    config["active_profile"] = name
    _resync(config)


def set_field(config: Config, key: str, value: Optional[str]) -> None:
    """Validate and set ``key`` on the active profile."""
    name = config["active_profile"]
    profile: Dict[str, object] = dict(config["profiles"][name])
    profile[key] = validate.profile_value(key, value)
    config["profiles"][name] = _normalize_profile(profile)
    _resync(config)


def create_profile(config: Config, name: str, from_profile: Optional[str] = None) -> None:
    name = validate.profile_name(name)
    if name in config["profiles"]:
        raise UsageError(f"Profile already exists: {name}")
    source = from_profile or config["active_profile"]
    if source not in config["profiles"]:
        raise UsageError(f"Source profile not found: {source}")
    config["profiles"][name] = deepcopy(config["profiles"][source])
    config["profiles"][name]["people"] = None  # their passwords are the other profile's
    config["profiles"][name]["guest_ssid"] = None
    _resync(config)


def _profile_named(config: Config, name: Optional[str]) -> Profile:
    """Profile ``name`` if it exists, else the active one."""
    profiles = config["profiles"]
    return profiles[name] if name is not None and name in profiles else profiles[config["active_profile"]]


def set_blocked(config: Config, mac: str, blocked: bool, profile_name: Optional[str] = None) -> bool:
    """Add ``mac`` to (or remove it from) a profile's blocklist; True if that changed it.

    The profile is ``profile_name`` if it exists, else the active one.
    """
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = list(profile.get("blocked_macs") or [])
    if (mac in current) == blocked:
        return False
    current = current + [mac] if blocked else [m for m in current if m != mac]
    profile["blocked_macs"] = current or None
    _resync(config)
    return True


def set_limit(config: Config, mac: str, kbps: Optional[int], profile_name: Optional[str] = None) -> bool:
    """Save (or with None, remove) a speed limit in a profile; True if that changed it.

    The profile is ``profile_name`` if it exists, else the active one.
    """
    mac = validate.mac(mac)
    if kbps is not None:
        kbps = validate.kbps(str(kbps))
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("client_limits") or {})
    if current.get(mac) == kbps:
        return False
    if kbps is None:
        current.pop(mac, None)
    else:
        current[mac] = kbps
    profile["client_limits"] = current or None
    _resync(config)
    return True


def set_cap(config: Config, mac: str, mb: Optional[int], profile_name: Optional[str] = None) -> bool:
    """Give a device its own data cap in MB (0: no cap for it; None: the profile's data_cap again),
    in ``profile_name`` if it exists, else the active profile; True if that changed it."""
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("client_caps") or {})
    if current.get(mac) == mb:
        return False
    if mb is None:
        current.pop(mac, None)
    else:
        current[mac] = mb
    profile["client_caps"] = current or None
    _resync(config)
    return True


def set_paused(config: Config, mac: str, paused: bool, profile_name: Optional[str] = None) -> bool:
    """Pause a device (no internet), or resume it, in ``profile_name`` if it exists, else the
    active profile; True if that changed it."""
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = list(profile.get("paused_macs") or [])
    if (mac in current) == paused:
        return False
    if paused:
        current.append(mac)
    else:
        current.remove(mac)
    profile["paused_macs"] = current or None
    _resync(config)
    return True


def set_downtime(config: Config, mac: str, when: Optional[str], profile_name: Optional[str] = None) -> bool:
    """When a device has no internet ("21:00-07:00 mon-fri"; None: always has it), in ``profile_name``
    if it exists, else the active profile; True if that changed it."""
    mac = validate.mac(mac)
    when = validate.downtime(when) if when is not None else None
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("client_downtime") or {})
    if current.get(mac) == when:
        return False
    if when is None:
        current.pop(mac, None)
    else:
        current[mac] = when
    profile["client_downtime"] = current or None
    _resync(config)
    return True


def set_screen_time(config: Config, mac: str, minutes: Optional[int], profile_name: Optional[str] = None) -> bool:
    """How many minutes a day a device has internet (None: no limit), in ``profile_name`` if it
    exists, else the active profile; True if that changed it."""
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("client_screen_time") or {})
    if current.get(mac) == minutes:
        return False
    if minutes is None:
        current.pop(mac, None)
    else:
        current[mac] = minutes
    profile["client_screen_time"] = current or None
    _resync(config)
    return True


def set_address(config: Config, mac: str, number: Optional[int], profile_name: Optional[str] = None) -> bool:
    """The last number of a device's fixed address (None: any address, so no ports lead to it either),
    in ``profile_name`` if it exists, else the active profile; True if that changed it."""
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("client_addresses") or {})
    if current.get(mac) == number:
        return False
    if number is None:
        current.pop(mac, None)
        ports = profile.get("port_forwards") or {}
        kept = {outside: inside for outside, inside in ports.items() if not inside.startswith(f"{mac}/")}
        profile["port_forwards"] = kept or None
    else:
        taken = next((other for other, used in current.items() if used == number), None)
        if taken is not None:
            raise UsageError(f"{taken} has the address ending in .{number} already.")
        current[mac] = number
    profile["client_addresses"] = current or None
    _resync(config)
    return True


def set_forward(config: Config, outside: str, inside: Optional[str], profile_name: Optional[str] = None) -> bool:
    """Lead this computer's port ``outside`` ("8080/tcp") to a device's, ``inside`` ("MAC/80"; None: to
    none any more), in ``profile_name`` if it exists, else the active profile; True if that changed it."""
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("port_forwards") or {})
    if current.get(outside) == inside:
        return False
    if inside is None:
        current.pop(outside, None)
    else:
        current[outside] = inside
    profile["port_forwards"] = current or None
    give_addresses(profile)
    _resync(config)
    return True


def set_site_blocked(
    config: Config, site: str, blocked: bool, mac: Optional[str] = None, profile_name: Optional[str] = None
) -> bool:
    """Block a site (None ``mac``: for every device), or stop that, in ``profile_name`` if it exists,
    else the active profile; True if that changed it."""
    profile = _profile_named(config, profile_name)
    of_devices = dict(profile["client_blocked_sites"] or {})
    current = list((of_devices.get(mac) if mac else profile["blocked_sites"]) or [])
    if (site in current) == blocked:
        return False
    if blocked:
        current.append(site)
    else:
        current.remove(site)
    if mac is None:
        profile["blocked_sites"] = current or None
    elif current:
        of_devices[mac] = current
    else:
        of_devices.pop(mac)
    profile["client_blocked_sites"] = of_devices or None
    _resync(config)
    return True


def set_vpn(config: Config, vpn: Optional[str], macs: Optional[Sequence[str]], profile_name: Optional[str]) -> bool:
    """Send the devices ``macs`` (None: all) through ``vpn`` (None: through none), as :func:`set_site_blocked`."""
    profile = _profile_named(config, profile_name)
    chosen = sorted({validate.mac(mac) for mac in macs}) if macs is not None else None
    if (profile["vpn"], profile["vpn_devices"]) == (vpn, chosen):
        return False
    profile["vpn"], profile["vpn_devices"] = validate.vpn(vpn), chosen
    _resync(config)
    return True


def set_block_ads(config: Config, on: bool, profile_name: Optional[str] = None) -> bool:
    """Block ads, or stop that, as :func:`set_site_blocked`."""
    profile = _profile_named(config, profile_name)
    if profile["block_ads"] == on:
        return False
    profile["block_ads"] = on
    _resync(config)
    return True


def person_named(config: Config, name: str, profile_name: Optional[str] = None) -> str:
    """The person ``name`` (any case) of a profile, as saved; UsageError without one."""
    people = _profile_named(config, profile_name)["people"] or []
    found = next((person for person in people if person.casefold() == name.strip().casefold()), None)
    if found is None:
        raise UsageError(f"Nobody called '{name}' has a password of their own.", hints=["List them: twinfi people"])
    return found


def set_person(config: Config, name: str, has_password: bool, profile_name: Optional[str] = None) -> None:
    """Note that ``name`` has a password of their own, or hasn't any more, in ``profile_name`` if it
    exists, else the active profile."""
    profile = _profile_named(config, profile_name)
    others = [person for person in profile["people"] or [] if person.casefold() != name.casefold()]
    if has_password and len(others) != len(profile["people"] or []):
        raise UsageError(f"{name} has a password already.", hints=[f"Show it: sudo twinfi people show '{name}'"])
    profile["people"] = [*others, name] if has_password else others or None
    _resync(config)


def set_guest_ssid(config: Config, ssid: Optional[str], profile_name: Optional[str] = None) -> None:
    """Name the guest network of a profile (None: it has none), as :func:`set_person`."""
    profile = _profile_named(config, profile_name)
    if ssid is not None and validate.ssid(ssid) == profile["ssid"]:
        raise UsageError("The guest network needs a name of its own, or devices can't tell the two apart.")
    profile["guest_ssid"] = ssid
    _resync(config)


def change_group(config: Config, name: str, change: groups.Change, profile_name: Optional[str] = None) -> str:
    """Change the group ``name`` (any case; UsageError without one), as :func:`set_person`; its name as saved."""
    saved = _profile_named(config, profile_name)["device_groups"] or {}
    name = groups.named(saved, name)
    change(saved[name])
    _resync(config)
    return name


def add_to_group(config: Config, name: str, macs: Sequence[str], profile_name: Optional[str] = None) -> Dict[str, str]:
    """Put ``macs`` in the group ``name``, made if there is none, as :func:`set_person`. The groups they
    were in, and aren't any more."""
    profile = _profile_named(config, profile_name)
    saved = dict(profile["device_groups"] or {})
    name = groups.find(saved, name) or validate.group(name)
    group = saved.setdefault(name, groups.new())
    moved = {}
    for mac in macs:
        before = groups.of_device(saved, mac)
        if before == name:
            continue
        if before is not None:
            saved[before]["devices"].remove(mac)
            moved[mac] = before
        group["devices"].append(mac)
    profile["device_groups"] = saved
    _resync(config)
    return moved


def remove_group(config: Config, name: str, profile_name: Optional[str] = None) -> None:
    """Delete the group ``name``, as saved."""
    profile = _profile_named(config, profile_name)
    profile["device_groups"] = {k: group for k, group in (profile["device_groups"] or {}).items() if k != name} or None
    _resync(config)


def use_addresses(config: Config) -> None:
    """:func:`give_addresses` for the active profile."""
    give_addresses(config["profiles"][config["active_profile"]])
    _resync(config)


def give_addresses(profile: Profile) -> None:
    """Give a fixed address to every device that a port leads to: past those handed out by DHCP."""
    addresses = dict(profile["client_addresses"] or {})
    for inside in (profile["port_forwards"] or {}).values():
        mac = inside.partition("/")[0]
        if mac not in addresses:
            addresses[mac] = free_address(addresses)
    profile["client_addresses"] = addresses or None


def free_address(addresses: Mapping[str, int]) -> int:
    """A last number no device of ``addresses`` has: past those DHCP hands out, if any is left there."""
    first, last = validate.ADDRESS_NUMBERS
    numbers: List[int] = [
        *range(validate.ADDRESS_DYNAMIC_LAST + 1, last + 1),
        *range(first, validate.ADDRESS_DYNAMIC_LAST + 1),
    ]
    return next(number for number in numbers if number not in addresses.values())


def offline(profile: Settings, now: datetime, used: Optional[Mapping[str, int]] = None) -> Set[str]:
    """The devices without internet at ``now`` (local time): paused, in their downtime, or past their
    screen time, by the seconds they ``used`` that day; by their own settings or their group's."""
    profile = groups.with_groups(profile)
    downtime, screen_time = profile["client_downtime"] or {}, profile["client_screen_time"] or {}
    return (
        set(profile["paused_macs"] or [])
        | {mac for mac, when in downtime.items() if window.parse(*when.split(" ", 1)).covers(now)}
        | {mac for mac, minutes in screen_time.items() if (used or {}).get(mac, 0) >= minutes * 60}
    )


def set_pass(config: Config, mac: str, until: Optional[datetime], profile_name: Optional[str] = None) -> bool:
    """Give a device a guest pass until ``until`` (None: call it off), in ``profile_name`` if
    it exists, else the active profile; True if that changed it. The caller unblocks it."""
    mac = validate.mac(mac)
    profile = _profile_named(config, profile_name)
    current = dict(profile.get("guest_passes") or {})
    when = until.isoformat() if until is not None else None
    if current.get(mac) == when:
        return False
    if when is None:
        current.pop(mac, None)
    else:
        current[mac] = when
    profile["guest_passes"] = current or None
    _resync(config)
    return True


def ended_passes(passes: Optional[Mapping[str, str]], now: datetime) -> List[str]:
    """The devices whose guest pass ended by ``now``."""
    return [mac for mac, when in (passes or {}).items() if datetime.fromisoformat(when) <= now]


def end_passes(config: Config, now: datetime, profile_name: Optional[str] = None) -> List[str]:
    """Block the devices whose guest pass ended by ``now``, and drop those passes; the devices."""
    profile = _profile_named(config, profile_name)
    ended = ended_passes(profile.get("guest_passes"), now)
    for mac in ended:
        set_pass(config, mac, None, profile_name)
        set_blocked(config, mac, True, profile_name)
    return ended


def delete_profile(config: Config, name: str, running: Optional[str] = None) -> None:
    """Delete profile ``name``; ``running`` is the running hotspot's profile, which must stay."""
    if name not in config["profiles"]:
        raise UsageError(f"Profile not found: {name}")
    if name == "default":
        raise UsageError("The default profile cannot be deleted.")
    if name == config["active_profile"]:
        raise UsageError("Cannot delete the active profile.", hints=["Switch first: sudo twinfi profile use default"])
    if name == running:
        raise UsageError(f"The running hotspot uses profile '{name}'.", hints=["Stop it first: sudo twinfi stop"])
    del config["profiles"][name]
    _resync(config)
