"""Pure helpers for the GTK UI (no GTK imports, unit-testable)."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Collection, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple, TypedDict
from urllib.parse import urlencode
from xml.sax.saxutils import escape

from twinfi_cli import units
from twinfi_cli.config import groups, sites, validate
from twinfi_cli.schema import (
    AdListJson,
    AutostartJson,
    ClientJson,
    Detect,
    DeviceGroup,
    Finding,
    HotspotJson,
    ScheduleJson,
    Settings,
    SpeedJson,
    Status,
    StatusConfig,
    UsageDays,
)
from twinfi_cli.share import qr_matrix

APP_ID = "com.github.twinfi.Gtk"
# The tray shows the app's own icon: theme Wi-Fi icons look like the network applet's.
TRAY_ICON_ON = f"{APP_ID}-symbolic"
TRAY_ICON_OFF = f"{APP_ID}-off-symbolic"
TRAY_ICON_ERROR = f"{APP_ID}-error-symbolic"
TRAY_ICONS = (TRAY_ICON_ON, TRAY_ICON_OFF, TRAY_ICON_ERROR)
POLL_INTERVAL = 2  # seconds between status refreshes
USAGE_INTERVAL = 30  # between looks at the usage history, which the watcher adds to as often
HIDDEN_POLL_INTERVAL = 15  # the same while only the tray shows the status


def tray_icons_installed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when the system icon theme has the tray icons.

    Looks in ``$XDG_DATA_HOME/icons`` and each ``$XDG_DATA_DIRS`` entry's
    ``icons`` for ``hicolor/symbolic/apps/<name>.svg``, where the packages
    install them. Runs from source or pip don't have them there, and the tray
    must then send pixmaps only: an icon name the panel can't find shows as a
    "missing icon" picture on some panels.
    """
    env = os.environ if environ is None else environ
    data_home = env.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    data_dirs = (env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    roots = [Path(d) / "icons" for d in [data_home, *data_dirs] if d and os.path.isabs(d)]
    return all(any((root / "hicolor/symbolic/apps" / f"{name}.svg").is_file() for root in roots) for name in TRAY_ICONS)


class Choice(NamedTuple):
    value: str  # what the CLI takes
    label: str
    about: str = ""  # what it means, for a row's subtitle


class Choices:
    """A setting's options in a combo row: position <-> value, the first being the fallback."""

    def __init__(self, items: Sequence[Choice]):
        if not items:
            raise ValueError("A setting needs at least one choice.")
        self.items: Tuple[Choice, ...] = tuple(items)

    @classmethod
    def of(cls, values: Sequence[str], text: Mapping[str, Tuple[str, str]]) -> Choices:
        """``values`` (the CLI's, in its order) worded by ``text``; one without wording is a bug."""
        missing = [value for value in values if value not in text]
        if missing:
            raise ValueError(f"No label for {', '.join(missing)}")
        return cls([Choice(value, *text[value]) for value in values])

    def __iter__(self) -> Iterator[Choice]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    @property
    def values(self) -> List[str]:
        return [choice.value for choice in self.items]

    @property
    def labels(self) -> List[str]:
        return [choice.label for choice in self.items]

    def at(self, index: int) -> Choice:
        """The choice at a row's selected position; the first if there is none there."""
        return self.items[index] if 0 <= index < len(self.items) else self.items[0]

    def index(self, value: Optional[str]) -> int:
        """The position of ``value``; 0 (the first, usually "automatic") if it isn't a choice."""
        return next((i for i, choice in enumerate(self.items) if choice.value == value), 0)

    def get(self, value: Optional[str]) -> Optional[Choice]:
        return next((choice for choice in self.items if choice.value == value), None)


# The settings' values come from the CLI (twinfi_cli/config/validate.py); the app
# only words them, so a value added there must be worded here (the import fails).
BANDS = Choices.of(validate.BANDS, {"auto": ("Automatic", ""), **{b: (validate.band_name(b), "") for b in ("bg", "a")}})
METHODS = Choices.of(
    validate.METHODS,
    {
        "auto": ("Automatic", "Best for your card and network"),
        "hostapd": ("hostapd", "Same channel; fastest; device control"),
        "nmcli": ("NetworkManager", "Same channel; no blocking or allowlist"),
        "p2p": ("Wi-Fi Direct", "Own channel; shares the radio's speed"),
        "nmcli-single": ("Hotspot only", "Wi-Fi disconnects while it runs"),
    },
)
WIDTHS = Choices.of(
    validate.WIDTHS,
    {
        "auto": ("Automatic", "Fast where it's known to work"),
        "wide": ("Fastest", "Wide channel and Wi-Fi 6 if the card can"),
        "20": ("Most compatible", "20 MHz channel; try this if devices drop"),
    },
)
SECURITY = Choices.of(
    validate.SECURITY,
    {
        "auto": ("WPA2 and WPA3", "WPA3 for devices that support it, in hostapd mode"),
        "wpa2": ("WPA2 only", "For devices that won't join a WPA2/WPA3 network"),
    },
)
METERED = Choices.of(
    validate.METERED,
    {
        "auto": ("Automatic", "Phones save data when this computer's connection is metered"),
        "yes": ("Metered", "Phones hold back updates and backups on the hotspot"),
        "no": ("Not metered", "Phones use the hotspot like any Wi-Fi"),
    },
)

DATA_CAP_PERIOD = Choices.of(
    validate.DATA_CAP_PERIODS,
    {
        "session": ("While the hotspot runs", "A device past the cap stays slow until the hotspot stops"),
        "daily": ("Every day", "The cap starts again at midnight"),
    },
)


TOTAL_CAP_ACTION = Choices.of(
    validate.TOTAL_CAP_ACTIONS,
    {
        "slow": ("Slow all devices", "Enough for messages, not for video"),
        "stop": ("Stop the hotspot", "Until you start it again"),
    },
)


def security_note(security: str, method: str) -> str:
    """The Security row's subtitle: what the choice means with the chosen method."""
    if security == "auto" and method not in ("auto", "hostapd"):
        chosen = METHODS.get(method)
        return f"With the {chosen.label if chosen else method} method: WPA2 only. WPA3 needs hostapd"
    chosen = SECURITY.get(security)
    return chosen.about if chosen else ""


_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# Channels people can pick; the card may still forbid some (twinfi then says so).
CHANNELS = {
    "bg": [str(n) for n in range(1, 14)],
    "a": ["36", "40", "44", "48", "149", "153", "157", "161", "165"],
}
CHANNELS["auto"] = CHANNELS["bg"] + CHANNELS["a"]


def ipv6_note(method: str) -> str:
    """What the IPv6 switch does with the method chosen."""
    if method in ("nmcli", "nmcli-single"):
        return "This method shares IPv4 only: choose hostapd or Wi-Fi Direct"
    note = "Devices get IPv6 too, if this computer has it"
    return f"{note}; needs hostapd or Wi-Fi Direct" if method == "auto" else note


def channel_options(band: str) -> Choices:
    """The channel setting's choices on ``band``, "auto" first."""
    channels = CHANNELS.get(band, CHANNELS["bg"])
    return Choices([Choice("auto", "Automatic (least crowded)")] + [Choice(c, f"Channel {c}") for c in channels])


IDLE_STOP_PRESETS = (15, 30, 60, 120)  # minutes


def idle_stop_value(minutes: Optional[int]) -> str:
    """The idle_stop setting as the CLI takes it: "off" or a number of minutes."""
    return str(minutes) if minutes else "off"


def idle_stop_options(minutes: Optional[int]) -> Choices:
    """The idle_stop row's choices, "never" first; a time set with the CLI is kept as a choice."""
    times = sorted(set(IDLE_STOP_PRESETS) | ({minutes} if minutes else set()))
    return Choices(
        [Choice("off", "Never", "The hotspot runs until you stop it")]
        + [Choice(str(m), f"After {units.duration(m * 60)}", "When no device is connected") for m in times]
    )


DATA_CAP_PRESETS = (500, 1000, 2000, 5000, 10000)  # MB


def data_cap_value(mb: Optional[int]) -> str:
    """The data_cap setting as the CLI takes it: "off" or a number of MB."""
    return str(mb) if mb else "off"


def _cap_sizes(mb: Optional[int]) -> List[Choice]:
    sizes = sorted(set(DATA_CAP_PRESETS) | ({mb} if mb else set()))
    return [Choice(str(s), units.megabytes(s), "Then that device is slowed") for s in sizes]


def data_cap_options(mb: Optional[int]) -> Choices:
    """The data_cap row's choices, "no cap" first; a size set with the CLI is kept as a choice."""
    return Choices([Choice("off", "No cap", "Devices use as much as they like"), *_cap_sizes(mb)])


TOTAL_CAP_PRESETS = (1000, 5000, 10000, 20000, 50000, 100000)  # MB


def total_cap_options(mb: Optional[int]) -> Choices:
    """The total_cap row's choices, "no cap" first; a size set with the CLI is kept as a choice."""
    sizes = sorted(set(TOTAL_CAP_PRESETS) | ({mb} if mb else set()))
    about = "Counted for all devices together"
    return Choices(
        [Choice("off", "No cap", "Devices together use as much as they like")]
        + [Choice(str(size), units.megabytes(size), about) for size in sizes]
    )


def device_cap_value(mb: Optional[int]) -> str:
    """A device's own cap (``client_caps``) as a choice: "" none of its own, "off" no cap for it, or MB."""
    return "" if mb is None else data_cap_value(mb)


def device_cap_options(own: Optional[int], profile: Optional[int]) -> Choices:
    """A device's cap: the profile's (``profile`` MB) first, none, or its own; one set with the CLI is kept."""
    inherited = units.megabytes(profile) if profile else "no cap"
    return Choices([Choice("", f"Profile's ({inherited})"), Choice("off", "No cap"), *_cap_sizes(own)])


def other_profile_runs(data: Status) -> bool:
    """Does the hotspot run another profile than the active one, whose settings are all the status has?
    The CLI saves what you set for a device in the running one."""
    hotspot, config = data["hotspot"], data["config"]
    running = hotspot["profile"] if hotspot else None
    return running in config["profiles"] and running != config["active_profile"]


def device_caps(data: Status) -> Optional[Dict[str, int]]:
    """MAC -> own cap in MB (0: none) in the running profile; None if they aren't known."""
    return None if other_profile_runs(data) else data["config"]["client_caps"] or {}


def guest_passes(data: Status) -> Optional[Dict[str, str]]:
    """MAC -> when its guest pass ends (ISO 8601) in the running profile; None if they aren't known."""
    return None if other_profile_runs(data) else data["config"]["guest_passes"] or {}


# How long a guest pass can last, as the CLI takes it (validate.pass_length).
PASS_LENGTHS = Choices(
    [
        Choice("1h", "1 hour"),
        Choice("3h", "3 hours"),
        Choice("8h", "8 hours"),
        Choice("1d", "1 day"),
        Choice("7d", "1 week"),
    ]
)


_SCHEDULE_DAYS = (
    Choice("daily", "Every day"),
    Choice("mon-fri", "Monday to Friday"),
    Choice("sat,sun", "Weekends"),
)
_DOWNTIME_DAYS = (
    Choice("daily", "Every day"),
    Choice("mon-thu,sun", "Sunday to Thursday"),
    Choice("mon-fri", "Monday to Friday"),
    Choice("sat,sun", "Weekends"),
)
_CLOCK_RE = re.compile(r"([0-9]{1,2}):([0-9]{2})")


def _clock(text: str) -> str:
    """``text`` as HH:MM; ValueError, worded for display, if it isn't a time."""
    match = _CLOCK_RE.fullmatch(text.strip())
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ValueError(f"“{text.strip()}” isn't a time. Use HH:MM, from 00:00 to 23:59.")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def schedule_window(on: str, off: str) -> str:
    """The times as ``twinfi schedule`` takes them ("08:00-23:00"); ValueError says what's wrong."""
    return _times(on, off, "The hotspot can't start and stop at the same time.")


def _times(on: str, off: str, same: str) -> str:
    start, stop = _clock(on), _clock(off)
    if start == stop:
        raise ValueError(same)
    return f"{start}-{stop}"


def schedule_day_options(days: str) -> Choices:
    """The schedule's days; ``days`` set with the CLI ("mon,wed-fri") are kept as a choice."""
    return _day_options(_SCHEDULE_DAYS, days)


def _day_options(offered: Sequence[Choice], days: str) -> Choices:
    known = any(choice.value == days for choice in offered)
    label = ", ".join("–".join(day.capitalize() for day in part.split("-")) for part in days.split(","))
    return Choices([*offered, *([] if known else [Choice(days, label)])])


def _days_text(options: Choices, days: str) -> str:
    chosen = options.get(days)
    return "every day" if days == "daily" else chosen.label if chosen else days


def downtime_times(on: str, off: str) -> str:
    """The times as ``twinfi clients downtime`` takes them; ValueError says what's wrong."""
    return _times(on, off, "Downtime can't start and end at the same time.")


def downtime_day_options(days: str) -> Choices:
    """The days downtime begins, as :func:`schedule_day_options`."""
    return _day_options(_DOWNTIME_DAYS, days)


def downtime_text(when: Optional[str]) -> str:
    """A device's downtime ("21:00-07:00 daily"; None: none) in a line."""
    if not when:
        return "Its internet is on all day"
    times, _, days = when.partition(" ")
    return f"No internet {times.replace('-', '–')}, {_days_text(downtime_day_options(days), days)}"


def downtimes(data: Status) -> Optional[Dict[str, str]]:
    """MAC -> when it has no internet, in the running profile; None if that isn't known."""
    return None if other_profile_runs(data) else data["config"]["client_downtime"] or {}


SCREEN_TIME_PRESETS = (30, 60, 90, 120, 180, 240, 360)  # minutes


def screen_time_value(minutes: Optional[int]) -> str:
    """A device's screen time as a choice, and as the CLI takes it: "off", or minutes."""
    return "off" if minutes is None else f"{minutes}m"


def screen_time_options(minutes: Optional[int]) -> Choices:
    """A device's screen time; one set with the CLI (``minutes``) is kept as a choice."""
    lengths = sorted(set(SCREEN_TIME_PRESETS) | ({minutes} if minutes else set()))
    return Choices(
        [Choice("off", "No limit"), *(Choice(screen_time_value(m), f"{units.duration(m * 60)} a day") for m in lengths)]
    )


def screen_times(data: Status) -> Optional[Dict[str, int]]:
    """MAC -> its minutes of internet a day, in the running profile; None if they aren't known."""
    return None if other_profile_runs(data) else data["config"]["client_screen_time"] or {}


def screen_time_used(minutes: Optional[int], used: Optional[int]) -> str:
    """How much of its ``minutes`` a day the device ``used`` today (seconds), in a line."""
    if minutes is None:
        return "How long it has internet each day"
    if used is None:
        return "Then no internet until midnight"
    if used >= minutes * 60:
        return "Used up: no internet until midnight"
    return f"{units.duration(used)} of {units.duration(minutes * 60)} used today"


def device_groups(data: Status) -> Optional[Dict[str, DeviceGroup]]:
    """The groups of devices, by name, in the running profile; None if they aren't known."""
    return None if other_profile_runs(data) else data["config"]["device_groups"] or {}


def device_group(data: Status, mac: str) -> Optional[Tuple[str, DeviceGroup]]:
    """The group that ``mac`` is in, with its name."""
    found = device_groups(data) or {}
    name = groups.of_device(found, mac)
    return (name, found[name]) if name is not None else None


def in_force(data: Status) -> Optional[Settings]:
    """The running profile, where each device has what holds for it by its group too; None if it isn't known."""
    return None if other_profile_runs(data) else groups.with_groups(data["config"])


NO_GROUP = Choices([Choice("", "None")])


def group_options(data: Status) -> Optional[Choices]:
    """The groups a device can be in; None if there are none, or they aren't known."""
    found = device_groups(data)
    return Choices([*NO_GROUP, *(Choice(name, name) for name in found)]) if found else None


def group_newcomers(data: Status, name: str) -> Dict[str, str]:
    """MAC -> title of the devices that could join the group ``name``: connected, or with a name."""
    found = device_groups(data) or {}
    macs = dict.fromkeys([*(client["mac"] for client in data["clients"] or []), *data["config"]["device_names"]])
    titles = {}
    for mac in macs:
        now = groups.of_device(found, mac)
        if now != name:
            titles[mac] = device_title(mac, data) + (f" (now in {now})" if now else "")
    return titles


def phone_options(data: Status, allowed: Sequence[str]) -> Optional[Choices]:
    """The devices that could be let control the hotspot: connected, or with a name; None if there are none.
    The first option is none of them: who controls the hotspot is chosen, never the first in a list."""
    macs = dict.fromkeys([*(client["mac"] for client in data["clients"] or []), *data["config"]["device_names"]])
    found = [Choice(mac, device_title(mac, data)) for mac in macs if mac not in allowed]
    return Choices([Choice("", "Choose one"), *found]) if found else None


def group_internet(group: DeviceGroup) -> Tuple[bool, str, Optional[int], str, Optional[str], str]:
    """What the group's rows about the internet show (pages.internet.Shown)."""
    minutes, when = group["screen_time"], group["downtime"]
    paused = "No internet until you resume it" if group["paused"] else "Its devices stay connected, without internet"
    each = "How long each device has internet a day"
    screen = f"{units.duration(minutes * 60)} a day for each device" if minutes else each
    return group["paused"], paused, minutes, screen, when, downtime_text(when)


def screen_text(own: Optional[int], used: Optional[int], group: Optional[Tuple[str, DeviceGroup]]) -> str:
    """How much of its screen time a device ``used`` today, by its ``own`` or its group's, in a line."""
    if own is None and group is not None and group[1]["screen_time"] is not None:
        return f"{screen_time_used(group[1]['screen_time'], used)} (group {group[0]})"
    return screen_time_used(own, used)


def device_downtime_text(own: Optional[str], group: Optional[Tuple[str, DeviceGroup]]) -> str:
    """When a device has no internet, by its ``own`` downtime or its group's, in a line."""
    if own is None and group is not None and group[1]["downtime"] is not None:
        return f"{downtime_text(group[1]['downtime'])} (group {group[0]})"
    return downtime_text(own)


def blocked_sites(data: Status, mac: Optional[str]) -> List[str]:
    """The sites blocked for everyone, or for ``mac`` alone, in the active profile."""
    config = data["config"]
    return (config["blocked_sites"] if mac is None else (config["client_blocked_sites"] or {}).get(mac)) or []


def site_options(blocked: Collection[str]) -> Choices:
    """What can be blocked: a site to type (""), or a service that isn't in ``blocked`` yet."""
    services = [Choice(name, service.title) for name, service in sites.SERVICES.items() if name not in blocked]
    return Choices([Choice("", "Another site…"), *services])


def typed_site(text: str) -> str:
    """A site as typed or pasted; ValueError says what's wrong."""
    found = validate.site_list(text) if validate.problem("blocked_sites", text) is None else None
    if not found or len(found) > 1:
        raise ValueError(f"“{text.strip()}” isn't a site: give a name such as example.com.")
    return found[0]


def sites_problem(data: Status) -> Optional[str]:
    """Why the hotspot on the air doesn't block sites, if it can't."""
    hotspot = data["hotspot"]
    if hotspot is None:
        return None
    if other_profile_runs(data):
        return f"It runs another profile ({hotspot['profile']}). Switch to that one on the Hotspot tab to change this."
    if not hotspot["subnet"]:
        return "Blocking sites needs the hostapd or Wi-Fi Direct method."
    return None


class Problem(NamedTuple):
    title: str
    about: str
    certain: bool = True  # else only something to look at


_FINDING_ICONS = {
    "paused": "media-playback-pause-symbolic",
    "data-cap": "network-transmit-receive-symbolic",
    "limit": "network-transmit-receive-symbolic",
    "weak-wifi": "network-wireless-signal-weak-symbolic",
    "slow-internet": "network-transmit-receive-symbolic",
    "slow-link": "network-wireless-signal-weak-symbolic",
    "weak-device": "network-wireless-signal-weak-symbolic",
}
_FINDING_BUTTONS = {"band": "Use 5 GHz", "width": "Use Fastest", "crowded": "Use Quieter"}


def speed_lines(speed: SpeedJson, data: Optional[Status]) -> List[Tuple[str, str]]:
    """What was measured, a title and a text for each: the internet connection first."""
    internet = speed["internet_mbps"]
    lines = [("Internet connection", "Not measured" if internet is None else f"{internet:g} Mbit/s to this computer")]
    for mac, rate in speed["devices"].items():
        title = device_title(mac, data) if data else mac
        lines.append((title, f"{rate:g} Mbit/s over the hotspot's Wi-Fi"))
    return lines


def finding_icon(finding: Finding) -> str:
    """The icon of something that slows the hotspot."""
    return _FINDING_ICONS.get(finding["cause"], "network-wireless-symbolic")


def finding_button(finding: Finding) -> str:
    """What the button that does something about it says; "" without one."""
    if finding["settings"]:
        return _FINDING_BUTTONS.get(finding["cause"], "Change")
    return "Show Device" if finding["device"] else ""


def people_problem(data: Status) -> Optional[Problem]:
    """Why people's own passwords don't work on the hotspot on the air, if they don't."""
    hotspot = data["hotspot"]
    if hotspot is None:
        return None
    if other_profile_runs(data):
        about = f"It runs another profile ({hotspot['profile']}). Switch to that one on the Hotspot tab to change this."
        return Problem("Not on this hotspot", about)
    if hotspot["method"] != "hostapd":
        return Problem("Not on this hotspot", "Passwords for people need the hostapd method.")
    if data["config"]["people"] and hotspot["security"] == "wpa2/wpa3":
        return Problem("Not in use yet", "Restart the hotspot to use these passwords.")
    return None


def guest_problem(data: Status, detect: Optional[Detect]) -> Optional[Problem]:
    """Why there is no guest network on the air, or can't be, if so."""
    hotspot, ssid = data["hotspot"], data["config"].get("guest_ssid")
    cap = detect["capability"] if detect else None
    if hotspot is not None and other_profile_runs(data):
        about = f"It runs another profile ({hotspot['profile']}). Switch to that one on the Hotspot tab to change this."
        return Problem("Not on this hotspot", about)
    if cap is not None and not cap.get("guest_network", True):
        return Problem("Not with this card", "Your Wi-Fi card can't run a second network next to its connection.")
    if hotspot is None or ssid is None or hotspot.get("guest"):
        return None
    if hotspot["method"] != "hostapd":
        return Problem("Not on this hotspot", "A guest network needs the hostapd method.")
    failed = next((note for note in hotspot["notes"] if note.startswith("No guest network: ")), None)
    return Problem("Not on the air", failed.partition(": ")[2] if failed else "Restart the hotspot to start it.")


def guest_state(data: Status) -> str:
    """The guest network in a few words, under its switch."""
    if data["config"].get("guest_ssid") is None or other_profile_runs(data):
        return "Off"
    if not data["hotspot"]:
        return "Starts with the hotspot"
    if not data["hotspot"].get("guest"):
        return "Not on the air"
    guests = sum(1 for client in data["clients"] if client.get("guest"))
    return f"On · {guests} {'device' if guests == 1 else 'devices'}"


def vpn_options(data: Optional[Status]) -> Choices:
    """The VPNs to choose from: the one that is up, those there are and the one set."""
    names = {vpn["name"]: vpn["up"] for vpn in data["vpns"]} if data else {}
    vpn = data["vpn"] if data else None
    if vpn is not None and vpn["setting"] != "auto":
        names.setdefault(vpn["setting"], False)
    found = [Choice(name, name if up else f"{name} (not connected)") for name, up in names.items()]
    return Choices([Choice("auto", "The one that is connected"), *found])


class FileState(NamedTuple):
    """How a VPN added from a file is."""

    up: bool
    connecting: bool
    waits: bool  # it is to be connected, but isn't
    about: str


def vpn_files(data: Status) -> Dict[str, FileState]:
    """The VPNs added from a file, by name."""
    waits = "Not connected now, twinfi keeps trying" if data["hotspot"] else "Connects when the hotspot runs"
    return {
        vpn["name"]: FileState(
            vpn["up"],
            vpn["connecting"],
            vpn["wanted"] and not vpn["up"] and not vpn["connecting"],
            "Connected"
            if vpn["up"]
            else "Connecting…"
            if vpn["connecting"]
            else waits
            if vpn["wanted"]
            else "Not connected",
        )
        for vpn in data["vpns"]
        if vpn["imported"]
    }


def vpn_problem(data: Status) -> Optional[Problem]:
    """Why devices that go through the VPN have no internet, or can't be sent through it here; or what to look
    at if something doesn't work."""
    hotspot, vpn = data["hotspot"], data["vpn"]
    if hotspot is not None and other_profile_runs(data):
        about = f"It runs another profile ({hotspot['profile']}). Switch to that one on the Hotspot tab to change this."
        return Problem("Not on this hotspot", about)
    if vpn is None:
        return None
    if vpn["problem"] is None:
        return Problem("Worth checking", vpn["hint"], certain=False) if vpn["hint"] else None
    if vpn["state"] == "not_applied":
        return Problem("Not protected", vpn["problem"])
    if hotspot is None:
        return Problem("Not connected now", f"{vpn['problem']} Devices will have no internet until it is.")
    return Problem("Needs attention" if vpn["interface"] else "No internet for these devices", vpn["problem"])


def vpn_state(data: Status) -> str:
    """What the VPN does for the devices, under its switch."""
    vpn = data["vpn"]
    if vpn is None or other_profile_runs(data):
        return "Off"
    if data["hotspot"] is None:
        return "Applies when the hotspot runs"
    if vpn["state"] == "not_applied":
        return "Not applied: devices may go past it"
    who = "Every device" if vpn["devices"] is None else _devices(len(vpn["devices"]))
    return f"{who} through {vpn['interface']}" if vpn["interface"] else f"{who} without internet until it is back"


def _devices(count: int) -> str:
    return "1 device" if count == 1 else f"{count} devices"


def vpn_newcomers(data: Status) -> Dict[str, str]:
    """MAC -> title of the devices that could be sent through the VPN: connected, or with a name."""
    chosen = (data["vpn"]["devices"] if data["vpn"] else None) or []
    macs = dict.fromkeys([*(client["mac"] for client in data["clients"] or []), *data["config"]["device_names"]])
    return {mac: device_title(mac, data) for mac in macs if mac not in chosen}


def people_devices(data: Status) -> Dict[str, str]:
    """Name -> the connected devices that joined with their password, as far as known: only a watcher sees it."""
    names = data["config"]["device_names"]
    return {
        name: ", ".join(names.get(c["mac"]) or client_title(c) for c in data["clients"] if c.get("person") == name)
        for name in data["config"]["people"] or []
    }


def site_titles(chosen: Sequence[str]) -> str:
    return ", ".join(map(sites.title, chosen))


def sites_saved(data: Status) -> Dict[str, List[str]]:
    """MAC -> the sites blocked for it alone, in the running profile."""
    return {} if other_profile_runs(data) else data["config"]["client_blocked_sites"] or {}


def ad_list_text(ad_list: Optional[AdListJson]) -> str:
    if ad_list is None:
        return "Not downloaded yet, so no ads are blocked"
    day = datetime.fromisoformat(ad_list["updated_at"]).astimezone().date()
    return f"{ad_list['names']:,} sites, downloaded {day.isoformat()}"


class Ports(NamedTuple):
    """A device's fixed address and the ports of this computer that lead to it."""

    fixed: bool
    about: str  # its address, in words
    forwards: Dict[str, str]  # "8080/tcp" -> in words


def device_ports(data: Status, mac: str) -> Optional[Ports]:
    """None if they aren't known, or this hotspot can't do either."""
    hotspot = data["hotspot"]
    if other_profile_runs(data) or hotspot is None or not hotspot["subnet"]:
        return None
    number = (data["config"]["client_addresses"] or {}).get(mac)
    network = hotspot["subnet"].rpartition(".")[0]
    about = f"Always {network}.{number}" if number is not None else "It may get another one when it joins again"
    found = {
        outside: port_text(outside, inside)
        for outside, inside in (data["config"]["port_forwards"] or {}).items()
        if inside.partition("/")[0] == mac
    }
    return Ports(number is not None, about, found)


def port_text(outside: str, inside: str) -> str:
    """A forward ("8080/tcp" to "MAC/80") in words, without the device."""
    (port, _, protocol), to_port = outside.partition("/"), inside.partition("/")[2]
    return f"Port {port}" + (f" to its port {to_port}" if to_port != port else "") + f" ({protocol.upper()})"


def addresses_saved(data: Status) -> Dict[str, str]:
    """MAC -> its saved address and ports in a line, in the running profile."""
    config = data["config"]
    if other_profile_runs(data):
        return {}
    ports: Dict[str, List[str]] = {}
    for outside, inside in (config["port_forwards"] or {}).items():
        ports.setdefault(inside.partition("/")[0], []).append(port_text(outside, inside))
    return {
        mac: "; ".join([f"Address ending in .{number}", *ports.get(mac, [])])
        for mac, number in (config["client_addresses"] or {}).items()
    }


def typed_port(text: str) -> str:
    """A port as typed; ValueError says what's wrong."""
    text = text.strip()
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= 65535):
        raise ValueError(f"“{text}” isn't a port: a number from 1 to 65535.")
    return str(int(text))


def paused_devices(data: Status) -> Optional[List[str]]:
    """The devices you paused, in the running profile; None if they aren't known."""
    return None if other_profile_runs(data) else data["config"]["paused_macs"] or []


class Internet(NamedTuple):
    paused: bool  # by you: it can be resumed
    text: str


def internet(data: Status, client: ClientJson, connected: bool = True) -> Internet:
    """Whether the device has internet now, and why not."""
    paused = paused_devices(data)
    if paused is None:
        return Internet(client["paused"], "No internet now" if client["paused"] else _PAUSE_TEXT)
    if client["mac"] in paused and connected and not client["paused"]:
        return Internet(True, "Paused, but it still has internet: this kernel can't stop it")
    if client["mac"] in paused:
        return Internet(True, "No internet until you resume it")
    group = device_group(data, client["mac"])
    if group is not None and group[1]["paused"]:
        if connected and not client["paused"]:
            return Internet(
                False, f"Its group {group[0]} is paused, but it still has internet: this kernel can't stop it"
            )
        return Internet(False, f"Its group {group[0]} is paused: no internet until you resume that")
    settings = groups.with_groups(data["config"])
    when = (settings["client_downtime"] or {}).get(client["mac"])
    minutes, used = (settings["client_screen_time"] or {}).get(client["mac"]), client["screen_time_seconds"]
    if client["paused"] and minutes and used is not None and used >= minutes * 60:
        return Internet(False, "Its screen time is used up: no internet until midnight")
    if client["paused"] and when:
        return Internet(False, f"In its downtime: no internet until {when.split()[0].split('-')[1]}")
    return Internet(False, _PAUSE_TEXT)


_PAUSE_TEXT = "It stays connected, without internet"


def schedule_text(schedule: ScheduleJson) -> str:
    """What is set, in a line."""
    if schedule is None:
        return "No schedule"
    on, off, days = schedule["on"], schedule["off"], schedule["days"]
    overnight = " (next day)" if off < on else ""
    return f"On {on}–{off}{overnight}, {_days_text(schedule_day_options(days), days)}"


@dataclass(frozen=True)
class NetworkForm:
    """What the Settings tab's network group holds, as chosen values."""

    ssid: str
    band: str
    channel: str
    width: str
    security: str
    metered: str
    method: str
    interface: str  # "": automatic
    hidden: bool
    isolate: bool  # devices reach the internet but not each other
    ipv6: bool  # devices get IPv6 too
    allowed_macs: List[str]  # empty: anyone with the password
    idle_stop: str  # "off" or minutes
    data_cap: str  # "off" or MB per device
    data_cap_period: str  # "session" or "daily"
    total_cap: str  # "off" or MB for all devices
    total_cap_action: str  # "slow" or "stop"

    def unwatched_note(self, autostart: Optional[AutostartJson]) -> Optional[str]:
        """What to say when this form asks for what only the watcher does, on a system where a
        hotspot started from the app has none (only systemd gives it one); else None."""
        if autostart is not None and autostart["init"] == "systemd":
            return None
        asked = [
            name
            for name, value in (
                ("Stop when unused", self.idle_stop),
                ("Data cap", self.data_cap if self.data_cap != "off" else self.total_cap),
            )
            if value != "off"
        ]
        if not asked:
            return None
        need, them = ("need", "them") if len(asked) > 1 else ("needs", "it")
        return (
            f"{' and '.join(asked)} {need} the watcher, which this system runs only for Start at boot. "
            f"A hotspot started from the app won't follow {them}."
        )

    def changes(self) -> Dict[str, str]:
        """The form as ``twinfi config --set KEY=VALUE`` settings."""
        return {
            "ssid": self.ssid,
            "band": self.band,
            "interface": self.interface or "auto",
            "hidden": "yes" if self.hidden else "no",
            "isolate": "yes" if self.isolate else "no",
            "ipv6": "yes" if self.ipv6 else "no",
            "method": self.method,
            "channel": self.channel,
            "width": self.width,
            "security": self.security,
            "metered": self.metered,
            "allowed_macs": ",".join(self.allowed_macs),
            "idle_stop": self.idle_stop,
            "data_cap": self.data_cap,
            "data_cap_period": self.data_cap_period,
            "total_cap": self.total_cap,
            "total_cap_action": self.total_cap_action,
        }


def parse_macs(text: str) -> List[str]:
    """MAC addresses separated by commas or spaces, as the CLI takes them; ValueError names a bad one."""
    macs: List[str] = []
    for item in re.split(r"[,\s]+", text.strip()):
        mac = item.lower().replace("-", ":")
        if not item:
            continue
        if not _MAC_RE.match(mac):
            raise ValueError(item)
        if mac not in macs:
            macs.append(mac)
    return macs


def deletable_profiles(config: StatusConfig, running: Optional[str] = None) -> List[str]:
    """Profiles that ``twinfi profile delete`` accepts: not the active one, not "default",
    not ``running``, the running hotspot's."""
    keep = (config.get("active_profile"), "default", running)
    return [name for name in config.get("profiles") or [] if name not in keep]


def qr_pixels(payload: str, scale: int = 10, border: int = 2) -> Optional[Tuple[int, bytes]]:
    """(side, RGB bytes) of a square QR code image, or None if the qrcode module is missing.

    Drawn straight from qrcode's module matrix, so no imaging library is needed.
    """
    matrix = qr_matrix(payload, border)
    if matrix is None:
        return None
    dark, light = b"\x00\x00\x00" * scale, b"\xff\xff\xff" * scale
    rgb = b"".join(b"".join(dark if module else light for module in row) * scale for row in matrix)
    return len(matrix) * scale, rgb


def band_label(band: Optional[str]) -> str:
    chosen = BANDS.get(band or "bg")
    return chosen.label if chosen else "2.4 GHz"


def format_rate(kbps: Optional[int]) -> str:
    if not kbps:
        return ""
    return f"{kbps / 1000:g} Mbit/s" if kbps >= 1000 else f"{kbps} kbit/s"


def client_title(client: ClientJson) -> str:
    """The name you gave the device, else the one it gives itself."""
    return client.get("name") or client.get("hostname") or "Unknown device"


def saved_device(mac: str, names: Mapping[str, str]) -> Tuple[str, str]:
    """Title and subtitle of a device that isn't connected: its name and MAC, or just the MAC."""
    name = names.get(mac)
    return (name, mac) if name else (mac, "")


# A device back within this many seconds rejoined (a hotspot restart, a phone
# waking up); it isn't announced again.
REJOIN_SECONDS = 300.0


MAX_KNOWN_DEVICES = 1000  # phones may change their address: the oldest are forgotten
SCREEN_TIME_WARN = 10 * 60  # seconds left


class JoinTracker:
    """Which devices joined the hotspot since the last status, to tell the user."""

    def __init__(self) -> None:
        self._last_seen: Dict[str, float] = {}  # MAC -> when it was last connected
        self._watching = False  # a status with the hotspot up was seen: the rest are joins

    def joined(self, data: Optional[Status], now: float) -> List[ClientJson]:
        """The devices in ``data`` that weren't connected a moment ago, oldest status first."""
        hotspot = data.get("hotspot") if data else None
        if not data or not hotspot:
            self._watching = False
            return []
        connected = data.get("clients") or []
        new = [
            client
            for client in connected
            if self._watching and now - self._last_seen.get(client["mac"], float("-inf")) > REJOIN_SECONDS
        ]
        # Devices already there when the app opens, or the hotspot starts, joined before: not news.
        self._watching = True
        self._last_seen.update((client["mac"], now) for client in connected)
        return new


class KnownDevices:
    """The devices seen on the hotspot before, so that a new one is news even if it joined unseen."""

    def __init__(self, macs: Optional[Iterable[str]]) -> None:
        self._macs = None if macs is None else dict.fromkeys(macs)  # last seen last; None: not kept yet

    @property
    def macs(self) -> Optional[List[str]]:
        """What to keep: the latest ones."""
        return None if self._macs is None else list(self._macs)[-MAX_KNOWN_DEVICES:]

    def new(self, data: Optional[Status], usage: Optional[UsageDays]) -> List[ClientJson]:
        """The connected devices never seen before, which now are. The first time, those in the usage
        history, with a name or connected are taken as known, and none is new."""
        if data is None:
            return []
        clients, named = data["clients"] or [], data["config"]["device_names"]
        if self._macs is None:
            if usage is None:
                return []  # not read yet: a device in it isn't new
            before = [*(mac for day in usage.values() for mac in day), *named]
            self._macs = dict.fromkeys([*before, *(client["mac"] for client in clients)])
            return []
        new = [client for client in clients if client["mac"] not in self._macs and client["mac"] not in named]
        for client in clients:
            self._macs.pop(client["mac"], None)
            self._macs[client["mac"]] = None  # to the end
        return new


class ScreenTimeTracker:
    """Whose screen time is almost, then all, used: news for the user, each once."""

    def __init__(self) -> None:
        self._left: Dict[str, int] = {}  # MAC -> seconds it had left when last seen

    def news(self, data: Optional[Status]) -> List[str]:
        """A sentence about each device; none about one seen for the first time."""
        if data is None:
            return []  # not known now
        settings = in_force(data) if data["hotspot"] else None
        limits = (settings["client_screen_time"] or {}) if settings else {}
        if not limits:
            self._left.clear()
            return []
        news = []
        for client in data["clients"] or []:
            mac, used = client["mac"], client["screen_time_seconds"]
            if mac not in limits or used is None:
                self._left.pop(mac, None)
                continue
            left, name = limits[mac] * 60 - used, device_title(mac, data)
            before = self._left.get(mac, 0)
            self._left[mac] = left
            if left <= 0 < before:
                news.append(f"{name} used up its screen time: no internet until midnight")
            elif 0 < left <= SCREEN_TIME_WARN < before:
                news.append(f"{name} has {units.duration(max(left, 60))} of screen time left today")
        return news


class CapTracker:
    """Which devices were slowed for passing the data_cap since the last status, to tell the user."""

    def __init__(self) -> None:
        self._seen: Optional[List[str]] = None  # the hotspot's capped list last time; None: none seen

    def capped(self, data: Optional[Status]) -> List[str]:
        """MAC addresses newly slowed in ``data``; none on the first status of a running hotspot."""
        hotspot = data.get("hotspot") if data else None
        if not data or not hotspot:
            if data is not None:  # stopped: a new hotspot starts afresh (a failed status changes nothing)
                self._seen = None
            return []
        now = hotspot.get("capped") or []
        new = [mac for mac in now if self._seen is not None and mac not in self._seen]
        self._seen = list(now)
        total, used = data["total_cap_bytes"], data["total_cap_used_bytes"]
        if total and used is not None and used >= total:
            return []  # every device is slowed for the hotspot's cap, not its own
        return new


def device_title(mac: str, data: Status) -> str:
    """What to call ``mac``: its given name, else the name a connected device gives itself, else the MAC."""
    given = data["config"]["device_names"].get(mac)
    hostname = next((c["hostname"] for c in data.get("clients") or [] if c["mac"] == mac), "")
    return given or hostname or mac


def capped_message(macs: Sequence[str], data: Status) -> str:
    """ "Pixel used its data cap and was slowed", or "3 devices used their data cap and were slowed: …"."""
    names = [device_title(mac, data) for mac in macs]
    if len(names) == 1:
        return f"{names[0]} used its data cap and was slowed"
    return f"{len(names)} devices used their data cap and were slowed: {', '.join(names)}"


def new_message(clients: Sequence[ClientJson]) -> str:
    """ "A new device joined the hotspot: Pixel 8", or "3 new devices joined the hotspot: …"."""
    names = [client.get("hostname") or client["mac"] for client in clients]
    return ("A new device" if len(names) == 1 else f"{len(names)} new devices") + (
        f" joined the hotspot: {', '.join(names)}"
    )


def joined_message(clients: Sequence[ClientJson]) -> str:
    """ "Pixel 8 joined the hotspot", or "3 devices joined the hotspot: …"."""
    names = [client_title(client) for client in clients]
    if len(names) == 1:
        return f"{names[0]} joined the hotspot"
    return f"{len(names)} devices joined the hotspot: {', '.join(names)}"


class Badge(NamedTuple):
    """A short state on a tint; ``style``: "success", "warning" or "" for neutral."""

    text: str
    style: str = ""


def client_badges(client: ClientJson, own_cap: Optional[int] = None, pass_ends: Optional[str] = None) -> List[Badge]:
    """The device's limits (``own_cap``: its own data cap in MB; 0: none; None: the profile's) and
    guest pass (``pass_ends``: when, if it has one)."""
    limit, badges = client["limit_kbps"], []
    if client.get("guest"):
        badges.append(Badge("Guest network"))
    if client["paused"]:
        badges.append(Badge("No internet", "warning"))
    if client["capped"]:
        badges.append(Badge(f"Data cap used, slowed to {format_rate(limit)}", "warning"))
    elif limit:
        badges.append(Badge(f"{format_rate(limit)} limit"))
    if own_cap is not None:
        badges.append(Badge(f"{units.megabytes(own_cap)} cap" if own_cap else "No data cap"))
    if pass_ends:
        badges.append(Badge(f"Guest until {units.moment(pass_ends)}"))
    return badges


class CapUsage(NamedTuple):
    fraction: float  # 0 to 1
    text: str


_CAP_PERIODS = {"daily": " today", "session": " since the hotspot started"}


def cap_usage(client: ClientJson, period: Optional[str]) -> Optional[CapUsage]:
    """How much of its data cap the device used (``period``: data_cap_period, None if not known);
    None without a cap, or if what it used isn't known."""
    cap, used = client["cap_bytes"], client["cap_used_bytes"]
    return _cap_use(cap, used, period) if cap and used is not None else None


def _cap_use(cap: int, used: int, period: Optional[str]) -> CapUsage:
    amounts = " of ".join(units.data_size(count).replace(".0 ", " ") for count in (used, cap))
    return CapUsage(min(used / cap, 1.0), f"{amounts} used{_CAP_PERIODS.get(period or '', '')}")


_TOTAL_CAP_ENDS = {"slow": "all devices are slowed", "stop": "the hotspot stops"}


def total_cap_usage(data: Optional[Status]) -> Optional[CapUsage]:
    """How much of the cap for all devices is used, and what happens then; None without one, or if it isn't known."""
    cap = data["total_cap_bytes"] if data else None
    used = data["total_cap_used_bytes"] if data else None
    if not data or not cap or used is None:
        return None
    if other_profile_runs(data):  # its settings aren't in the status
        return _cap_use(cap, used, None)
    config = data["config"]
    use = _cap_use(cap, used, config["data_cap_period"])
    ends = _TOTAL_CAP_ENDS.get(config["total_cap_action"])
    if not ends:
        return use
    then = f"{ends[0].upper()}{ends[1:]}" if use.fraction >= 1 else f"When it's used up, {ends}"
    return use._replace(text=f"{use.text}. {then}")


class TotalCapTracker:
    """When the cap for all devices is mostly, then all, used: news for the user, each once."""

    def __init__(self) -> None:
        self._share: Optional[float] = None  # as last seen; None: no running hotspot seen yet

    def news(self, data: Optional[Status]) -> Optional[str]:
        if data is None:
            return None  # not known now
        if not data["hotspot"]:
            self._share = None
            return None
        cap, used = data["total_cap_bytes"], data["total_cap_used_bytes"]
        share = used / cap if cap and used is not None else 0.0
        before, self._share = self._share, share
        if before is None:
            return None
        ends = "" if other_profile_runs(data) else _TOTAL_CAP_ENDS.get(data["config"]["total_cap_action"], "")
        if before < 1 <= share:
            return "The hotspot's data cap is used up." + (f" {ends[:1].upper()}{ends[1:]}." if ends else "")
        if before < validate.TOTAL_CAP_WARN <= share < 1:
            return f"{share:.0%} of the hotspot's data cap is used." + (f" When all of it is, {ends}." if ends else "")
        return None


def device_limit(data: Status, client: ClientJson, connected: bool = True) -> Optional[int]:
    """The speed limit you gave the device, in kbit/s; 0: none; None: not known (another profile than
    the active one runs, and the device is slowed for its data cap or no longer ``connected``)."""
    if not other_profile_runs(data):  # the settings in the status are the running hotspot's
        return (data["config"]["client_limits"] or {}).get(client["mac"], 0)
    return None if client["capped"] or not connected else client["limit_kbps"] or 0


def typed_limit(text: str, value: float) -> str:
    """kbit/s, in steps of 100, for the Mbit/s being typed; the field's last ``value`` while that isn't a number."""
    try:
        mbps = float(text.strip().replace(",", "."))
    except ValueError:
        mbps = value
    return str(round((min(max(mbps, 0), 1000) if math.isfinite(mbps) else value) * 10) * 100)


def client_address(client: ClientJson) -> str:
    return f"{client['ip'] or 'no address yet'} · {client['mac']}"


# What a device's name gives away, first match first: "iPad" before "computer", say. The names
# are whole words (digits and punctuation end one), or start one where marked with "*".
_DEVICE_ICONS = (
    ("video-display-symbolic", "tv webos* chromecast* roku* firetv* bravia* television*"),
    ("tablet-symbolic", "ipad* tablet* tab kindle*"),
    ("phone-symbolic", "phone* iphone* android* pixel* galaxy* oneplus* redmi* xiaomi* poco* moto* nokia* huawei*"),
    ("input-gaming-symbolic", "ps playstation* xbox* nintendo* switch steamdeck*"),
    ("printer-symbolic", "printer* epson* brother* canon* laserjet* officejet*"),
    ("computer-symbolic", "desktop* laptop* pc macbook* mac imac* thinkpad* notebook* windows* ubuntu* fedora*"),
)
UNKNOWN_DEVICE_ICON = "network-wireless-symbolic"


def device_icon(client: ClientJson) -> str:
    """An icon for the kind of device, if its names say: the one you gave it, then its own."""
    for name in (client["name"], client["hostname"]):
        words = re.findall(r"[a-z]+", name.lower())
        for icon, kinds in _DEVICE_ICONS:
            for kind in kinds.split():
                if any(word.startswith(kind[:-1]) if kind.endswith("*") else word == kind for word in words):
                    return icon
    return UNKNOWN_DEVICE_ICON


def signal_icon(dbm: Optional[int]) -> str:
    """The icon for :func:`units.signal_quality`; "" if the signal isn't known."""
    bars = {"good": "excellent", "fair": "ok", "weak": "weak"}.get(units.signal_quality(dbm))
    return f"network-wireless-signal-{bars}-symbolic" if bars else ""


def client_usage(client: ClientJson) -> str:
    """ "↓ 1.2 GB ↑ 84.2 MB · good signal · 25 min", leaving out what the driver didn't report."""
    down, up = units.data_size(client.get("download_bytes")), units.data_size(client.get("upload_bytes"))
    quality = units.signal_quality(client.get("signal_dbm"))
    parts = [
        " ".join(text for text in (f"↓ {down}" if down else "", f"↑ {up}" if up else "") if text),
        since_start(client),
        f"{quality} signal" if quality else "",
        units.duration(client.get("connected_seconds")),
    ]
    return " · ".join(p for p in parts if p)


def since_start(client: ClientJson) -> str:
    """ "1.8 GB since start" when the device used more than this connection shows (it reconnected)."""
    used = client.get("used_bytes")
    this = (client.get("download_bytes") or 0) + (client.get("upload_bytes") or 0)
    return f"{units.data_size(used)} since start" if used is not None and used > this else ""


def hero_text(data: Optional[Status]) -> Tuple[str, str, str]:
    """(title, subtitle, icon) for the status hero; ``data`` None: twinfi couldn't be run."""
    if not data:
        return "Status unavailable", "Could not run twinfi.", "dialog-warning-symbolic"
    hotspot = data.get("hotspot")
    if hotspot:
        count = len(data.get("clients") or [])
        devices = "1 device" if count == 1 else f"{count} devices"
        used = units.data_size(data.get("data_used_bytes"))
        subtitle = f"{hotspot['ssid']} · {devices} connected" + (f" · {used} used" if used else "")
        return "Hotspot is on", subtitle, "network-wireless-hotspot-symbolic"
    return "Hotspot is off", "Share this computer's internet over Wi-Fi.", "network-wireless-offline-symbolic"


class StatusCard(NamedTuple):
    """The top of the Hotspot tab."""

    title: str
    subtitle: str  # "": none
    icon: str
    badge: Badge


def status_card(data: Optional[Status], doing: str = "") -> StatusCard:
    """The running network's name, or that there is none; ``data`` None: twinfi couldn't be run.
    ``doing``: what is being done to the hotspot, such as "Starting…"."""
    title, subtitle, icon = hero_text(data)
    hotspot = data["hotspot"] if data else None
    badge = Badge("On", "success") if hotspot else Badge("Off") if data else Badge("Unavailable", "warning")
    if data and hotspot:
        stops = units.clock(data["idle_stop_at"])
        title, subtitle = hotspot["ssid"], f"Stops at {stops} unless a device connects" if stops else ""
    return StatusCard(title, subtitle, icon, Badge(doing) if doing else badge)


class StatTile(NamedTuple):
    label: str
    value: str


def stat_tiles(data: Optional[Status], now: datetime) -> List[StatTile]:
    """The running hotspot in numbers; none while it's off."""
    hotspot = data["hotspot"] if data else None
    if not data or not hotspot:
        return []
    try:
        seconds: Optional[int] = max(int((now - datetime.fromisoformat(hotspot["started_at"])).total_seconds()), 0)
    except (TypeError, ValueError):  # not a time, or one without a zone
        seconds = None
    return [
        StatTile("Devices", str(len(data["clients"]))),
        StatTile("Data used", units.data_size(data["data_used_bytes"]) or "–"),
        StatTile("Running for", units.duration(seconds) or "–"),
        StatTile("Band", band_label(hotspot["band"])),
    ]


def device_tiles(client: ClientJson) -> List[StatTile]:
    """A device's connection in numbers."""
    return [
        StatTile("Downloaded", units.data_size(client["download_bytes"]) or "–"),
        StatTile("Uploaded", units.data_size(client["upload_bytes"]) or "–"),
        StatTile("Signal", units.signal_quality(client["signal_dbm"]).capitalize() or "–"),
        StatTile("Connected for", units.duration(client["connected_seconds"]) or "–"),
    ]


# ── data used, day by day (`twinfi usage --json`) ──────────────────────────────

USAGE_DAYS = 30  # the longest period shown
DEVICES_SHOWN = 10  # by the data they used; the rest are added up


class DayUse(NamedTuple):
    day: date
    used: int  # bytes


class DeviceUse(NamedTuple):
    title: str
    mac: str  # "" if it's the title already
    used: int


def day_text(day: date) -> str:
    return day.strftime("%a %d %b")


def daily_usage(history: UsageDays, today: date, mac: Optional[str] = None) -> List[DayUse]:
    """What all devices, or ``mac``, used on each of the last USAGE_DAYS days; today is the last."""
    days = [today - timedelta(days=ago) for ago in range(USAGE_DAYS - 1, -1, -1)]
    records = [(day, history.get(day.isoformat(), {})) for day in days]
    return [DayUse(day, record.get(mac, 0) if mac else sum(record.values())) for day, record in records]


def period_tiles(history: Optional[UsageDays], today: date, mac: Optional[str] = None) -> List[StatTile]:
    """What all devices, or ``mac``, used today and lately (``history`` None: not known)."""
    counts = [use.used for use in daily_usage(history or {}, today, mac)]
    periods = (("Today", 1), ("Last 7 days", 7), ("Last 30 days", USAGE_DAYS))
    return [
        StatTile(label, units.data_size(sum(counts[-days:])) if history is not None else "–") for label, days in periods
    ]


def usage_tiles(history: UsageDays, today: date) -> List[StatTile]:
    busiest = max(daily_usage(history, today), key=lambda use: use.used)
    text = f"{busiest.day:%d %b}" if busiest.used else "–"
    return [*period_tiles(history, today), StatTile("Busiest day", text)]


def usage_by_device(history: UsageDays, today: date, data: Optional[Status]) -> List[DeviceUse]:
    """The devices by what they used in the last USAGE_DAYS days, most first."""
    totals: Dict[str, int] = {}
    for ago in range(USAGE_DAYS):
        for mac, count in history.get((today - timedelta(days=ago)).isoformat(), {}).items():
            totals[mac] = totals.get(mac, 0) + count
    names = {client["mac"]: client["hostname"] for client in data["clients"] if client["hostname"]} if data else {}
    names.update((data["config"]["device_names"] if data else None) or {})
    devices = [
        DeviceUse(*saved_device(mac, names), count)
        for mac, count in sorted(totals.items(), key=lambda t: (-t[1], t[0]))
    ]
    if len(devices) <= DEVICES_SHOWN:
        return devices
    rest = devices[DEVICES_SHOWN - 1 :]
    others = DeviceUse(f"{len(rest)} other devices", "", sum(device.used for device in rest))
    return [*devices[: DEVICES_SHOWN - 1], others]


# ── speed now ─────────────────────────────────────────────────────────────────

SPEED_BARS = 60
SPEED_BAR_SECONDS = 5.0  # what a bar stands for: 5 minutes in all
SPEED_MIN_SECONDS = 3.5  # looks closer together say little about the speed
SPEED_MAX_SECONDS = 60.0  # an average over longer (suspend) says little either: a gap in the graph


class Speed(NamedTuple):
    """Bits per second of all devices, from their side, between two looks at them."""

    download: float
    upload: float
    begin: float  # seconds
    end: float


def format_speed(bits: float) -> str:
    if bits < 1_000_000:
        return f"{bits / 1000:.0f} kbit/s"
    return f"{bits / 1e6:.1f} Mbit/s" if bits < 1e8 else f"{bits / 1e6:.0f} Mbit/s"


class SpeedTracker:
    """The hotspot's speed over the last minutes, from the growth of its devices' counters between looks."""

    def __init__(self) -> None:
        self.samples: List[Speed] = []
        self.devices: Dict[str, Speed] = {}  # MAC -> its speed between the last two looks
        self.known = False  # does the driver report what devices use?
        self._hotspot = ""  # its started_at
        self._counts: Dict[str, Tuple[int, int]] = {}
        self._at: Optional[float] = None

    def add(self, data: Optional[Status], now: float) -> None:
        """A look at ``now``, in seconds that also pass during suspend (``data`` None: it failed)."""
        if data is None:
            return
        hotspot = data["hotspot"]
        started = hotspot["started_at"] if hotspot else ""
        if started != self._hotspot:
            self.samples, self.known, self._hotspot, self._at = [], False, started, None
            self.devices = {}
        counts = {
            c["mac"]: (c["download_bytes"], c["upload_bytes"])
            for c in data["clients"]
            if c["download_bytes"] is not None and c["upload_bytes"] is not None
        }
        if not hotspot:
            return
        if data["clients"] and not counts:  # the driver doesn't say, or it didn't this once
            if self._at is not None and now - self._at > SPEED_MAX_SECONDS:
                self.samples, self.known, self._at = [], False, None
                self.devices = {}
            return
        self.known = self.known or bool(counts)
        if self._at is not None:
            seconds = now - self._at
            if seconds < SPEED_MIN_SECONDS:
                return
            self.devices = {}
            if seconds <= SPEED_MAX_SECONDS:
                self._measure(counts, self._at, now)
        self.samples = [s for s in self.samples if s.end > now - SPEED_BARS * SPEED_BAR_SECONDS]
        self._counts, self._at = counts, now

    def _measure(self, counts: Mapping[str, Tuple[int, int]], before: float, now: float) -> None:
        """Each device's speed since the look at ``before``, and all of them together."""
        for mac, count in counts.items():
            if mac in self._counts:  # else it just joined: what it used before isn't of this time
                down, up = (grown * 8 / (now - before) for grown in self._grown(self._counts[mac], count))
                self.devices[mac] = Speed(down, up, before, now)
        speeds = self.devices.values()
        self.samples.append(Speed(sum(s.download for s in speeds), sum(s.upload for s in speeds), before, now))

    def bars(self) -> List[Optional[Speed]]:
        """The speed in each of the SPEED_BARS up to the last look; None where it isn't known."""
        if self._at is None:
            return [None] * SPEED_BARS
        middles = [self._at - (ago + 0.5) * SPEED_BAR_SECONDS for ago in range(SPEED_BARS - 1, -1, -1)]
        return [next((s for s in self.samples if s.begin <= at < s.end), None) for at in middles]

    @staticmethod
    def _grown(before: Tuple[int, int], now: Tuple[int, int]) -> Tuple[int, int]:
        if now[0] < before[0] or now[1] < before[1]:  # it reconnected: counted from 0 again
            return now
        return now[0] - before[0], now[1] - before[1]


IDLE_BITS = 10_000  # below this, a device only keeps in touch
BUSY_BITS = 1_000_000  # below this, a device slows nobody down


def device_speed(speed: Optional[Speed]) -> str:
    """A device's speed now, in its row; "" if it isn't known."""
    if speed is None:
        return ""
    if speed.download + speed.upload < IDLE_BITS:
        return "Not using data now"
    return f"Now ↓ {format_speed(speed.download)} ↑ {format_speed(speed.upload)}"


def busiest_device(devices: Mapping[str, Speed]) -> Optional[str]:
    """The MAC of the device that uses more than half of what all use now, if that is a lot and there
    are others: what to look at when the hotspot is slow."""
    totals = {mac: speed.download + speed.upload for mac, speed in devices.items()}
    if len(totals) < 2:
        return None
    busiest = max(totals, key=lambda mac: totals[mac])
    return busiest if totals[busiest] >= BUSY_BITS and totals[busiest] > sum(totals.values()) / 2 else None


# ── graphs in words, for screen readers ───────────────────────────────────────


def speed_summary(bars: Sequence[Optional[Speed]]) -> str:
    begin, now = "Speed over the last 5 minutes: ", bars[-1] if bars else None
    if now is None:
        return begin + "measuring"
    peak = max(bar.download + bar.upload for bar in bars if bar)
    return (
        f"{begin}now download {format_speed(now.download)}, upload {format_speed(now.upload)}; "
        f"peak {format_speed(peak)} together"
    )


def usage_summary(days: Sequence[DayUse]) -> str:
    most = max(days, key=lambda use: use.used)
    return (
        f"Data used each day in the last {len(days)} days: today {units.data_size(days[-1].used)}; "
        f"most on {day_text(most.day)}, {units.data_size(most.used)}; "
        f"{units.data_size(sum(use.used for use in days))} in all"
    )


# ── keyboard shortcuts ────────────────────────────────────────────────────────


class Shortcut(NamedTuple):
    group: str
    title: str
    accels: Tuple[str, ...]
    action: str = ""  # "": a page handles the keys itself


WEBSITE = "https://github.com/krotrn/twinfi"


def new_issue_url(version: str) -> str:
    """The form for a bug report, with what is known filled in."""
    return f"{WEBSITE}/issues/new?{urlencode({'template': 'bug_report.yml', 'version': f'twinfi {version}'})}"


SHORTCUTS = (
    Shortcut("Go to", "Hotspot", ("<Control>1",), "win.show-page::hotspot"),
    Shortcut("Go to", "Devices", ("<Control>2",), "win.show-page::clients"),
    Shortcut("Go to", "Usage", ("<Control>3",), "win.show-page::usage"),
    Shortcut("Go to", "Settings", ("<Control>4", "<Control>comma"), "win.show-page::settings"),
    Shortcut("Go to", "Back to the list", ("Escape", "<Alt>Left")),
    Shortcut("General", "Refresh", ("<Control>r", "F5"), "win.refresh"),
    Shortcut("General", "Keyboard shortcuts", ("<Control>question", "F1"), "win.show-help-overlay"),
    Shortcut("General", "Close the window", ("<Control>w",), "window.close"),
    Shortcut("General", "Quit", ("<Control>q",), "app.quit"),
)


def shortcuts_ui() -> str:
    """The shortcuts window as GtkBuilder XML: GTK < 4.14 can't be given its sections from code."""

    def text(name: str, value: str) -> str:
        return f'<property name="{name}">{escape(value)}</property>'

    def row(shortcut: Shortcut) -> str:
        keys = text("title", shortcut.title) + text("accelerator", " ".join(shortcut.accels))
        return f'<child><object class="GtkShortcutsShortcut">{keys}</object></child>'

    groups = ""
    for group in dict.fromkeys(shortcut.group for shortcut in SHORTCUTS):
        rows = "".join(row(shortcut) for shortcut in SHORTCUTS if shortcut.group == group)
        groups += f'<child><object class="GtkShortcutsGroup">{text("title", group)}{rows}</object></child>'
    section = f'<object class="GtkShortcutsSection">{text("section-name", "shortcuts")}{groups}</object>'
    window = f'<object class="GtkShortcutsWindow" id="shortcuts">{text("modal", "1")}<child>{section}</child></object>'
    return f"<interface>{window}</interface>"


def addresses(hotspot: HotspotJson) -> str:
    """The networks devices get addresses from: IPv4, and IPv6 if they have it."""
    prefix = hotspot["ipv6"].get("prefix")
    return " · ".join(network for network in (hotspot["subnet"], str(prefix or "")) if network)


def uplink(data: Status) -> Optional[str]:
    """SSID of the Wi-Fi connection the hotspot shares, if still connected."""
    hotspot = data.get("hotspot")
    if not hotspot:
        return None
    for iface in data.get("interfaces") or []:
        if iface.get("name") == hotspot.get("base_interface") and iface.get("connected_ssid"):
            return iface["connected_ssid"]
    return None


def capability_rows(detect: Optional[Detect]) -> List[Tuple[str, str, bool]]:
    """(title, subtitle, ok) rows describing the hardware report."""
    if not detect:
        return []
    cap = detect.get("capability")
    if not cap:
        return []
    rows = [
        ("Hotspot (AP mode)", "The card can act as an access point", bool(cap.get("supports_ap"))),
        ("Keep Wi-Fi while hosting", "Hotspot and Wi-Fi connection at the same time", bool(cap.get("ap_sta"))),
    ]
    if cap.get("ap_sta"):
        p2p_ready = (detect.get("methods") or {}).get("p2p") == "ready"
        own_channel = not cap.get("same_channel_required") or p2p_ready
        subtitle = "Hotspot may use a different channel than your Wi-Fi"
        if cap.get("same_channel_required") and own_channel:
            subtitle += " (as a Wi-Fi Direct group)"
        rows.append(("Independent channel", subtitle, bool(own_channel)))
    if "guest_network" in cap:
        rows.append(("Guest network", "A second hotspot network, apart from yours", bool(cap["guest_network"])))
    if "ap_frequencies" in cap:
        # 6 GHz (from 5925 MHz) doesn't count: Linux drivers don't host there.
        five_ghz = any(5150 <= f < 5925 for f in cap["ap_frequencies"])
        rows.append(("Hotspot on 5 GHz", "Some 5 GHz channels allow starting a network", five_ghz))
    for name, state in (detect.get("methods") or {}).items():
        label = {"hostapd": "hostapd (client management)", "p2p": "Wi-Fi Direct (own channel)"}.get(
            name, "NetworkManager"
        )
        rows.append((label, "Ready" if state == "ready" else state.capitalize(), state == "ready"))
    return rows


class MenuItem(NamedTuple):
    """One tray menu entry; key "-" is a separator."""

    key: str
    label: str = ""
    enabled: bool = True
    visible: bool = True
    toggle: str = ""  # "radio" or "checkmark" to show ``checked``
    checked: bool = False
    children: Tuple[MenuItem, ...] = ()


SEPARATOR = MenuItem("-")
AUTOSTART_INITS = ("systemd", "openrc", "runit")


def tray_state(data: Optional[Status], busy: bool = False) -> Tuple[str, str, str, List[MenuItem]]:
    """(icon, tooltip title, tooltip body, menu items) for the tray icon.

    Like the window, profile and band can be changed only while the hotspot is
    off. Keys: "toggle", "share", "devices", "profile:<name>", "band:<band>",
    "autostart", "settings", "show", "quit".
    """
    title, subtitle, _ = hero_text(data)
    hotspot = bool(data and data.get("hotspot"))
    icon = TRAY_ICON_ERROR if not data else TRAY_ICON_ON if hotspot else TRAY_ICON_OFF
    config = data.get("config") if data else None
    autostart = data.get("autostart") if data else None
    if busy:
        title = "Working…"
    idle = bool(data) and not busy
    active = config.get("active_profile") if config else None
    profiles = tuple(
        MenuItem(f"profile:{name}", name, idle and not hotspot, True, "radio", name == active)
        for name in (config.get("profiles") if config else None) or []
    )
    current_band = (config.get("band") if config else None) or "bg"
    bands = tuple(
        MenuItem(f"band:{band}", label, idle and not hotspot, True, "radio", current_band == band)
        for band, label, _ in BANDS
    )
    items = [
        MenuItem("status", title, enabled=False),
        SEPARATOR,
        MenuItem("toggle", "Stop Hotspot" if hotspot else "Start Hotspot", idle),
        MenuItem("share", "Share…", not busy, hotspot),
        MenuItem("devices", "Connected Devices", visible=hotspot),
        SEPARATOR,
        MenuItem("profiles", "Profile", visible=len(profiles) > 1, children=profiles),
        MenuItem("bands", "Band", visible=bool(config), children=bands),
        MenuItem(
            "autostart",
            "Start Automatically",
            idle,
            bool(autostart and autostart.get("init") in AUTOSTART_INITS),
            "checkmark",
            bool(autostart and autostart.get("enabled")),
        ),
        MenuItem("settings", "Settings…"),
        SEPARATOR,
        MenuItem("show", "Open Hotspot Window"),
        MenuItem("quit", "Quit"),
    ]
    return icon, title, subtitle, items


def tray_status(data: Optional[Status], busy: bool = False, hide_when_off: bool = False) -> str:
    """StatusNotifierItem ``Status``: "Passive" lets the panel hide the icon.

    Only while the hotspot is known to be off and nothing is in progress, so an
    error or a pending change stays in view.
    """
    if hide_when_off and data and not data.get("hotspot") and not busy:
        return "Passive"
    return "Active"


def band_change(config: Optional[StatusConfig], band: str) -> Dict[str, str]:
    """Settings to save for a band switch; a fixed channel that doesn't fit it becomes automatic."""
    changes = {"band": band}
    channel = (config.get("channel") if config else None) or "auto"
    # With an automatic band, a fixed channel would decide the band.
    if channel != "auto" and (band == "auto" or channel not in CHANNELS.get(band, [])):
        changes["channel"] = "auto"
    return changes


def login_entry_path(env: Mapping[str, str] = os.environ) -> Path:
    """The XDG autostart entry that starts the app in the tray at login."""
    config = env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".config")
    return Path(config) / "autostart" / f"{APP_ID}.desktop"


def desktop_exec_arg(arg: str) -> str:
    """``arg`` written for a .desktop ``Exec=`` line (Desktop Entry spec, "The Exec key").

    Arguments with spaces or shell characters must be in double quotes, with
    ``"`` `` ` `` ``$`` ``\\`` escaped inside; ``%`` is a field code unless doubled. The
    file format then escapes each backslash once more.
    """
    arg = arg.replace("%", "%%")
    if any(ch in arg for ch in " \t\n\"'\\><~|&;$*?#()`"):
        arg = '"' + "".join("\\" + ch if ch in '"`$\\' else ch for ch in arg) + '"'
    return arg.replace("\\", "\\\\")


NIX_STORE = "/nix/store/"


def restart_command(started_as: str, hidden: bool) -> Optional[List[str]]:
    """What starts this app again after an update; None if it can't be found."""
    app = shutil.which(started_as) if started_as.endswith("twinfi-gtk") else None  # not `python3 -m twinfi_gui`
    app = app or shutil.which(_lasting_app())
    return [app, *(["--background"] if hidden else [])] if app else None


def _lasting_app() -> str:
    """Where the app is found at the next login too. In the Nix store, which comes first in the PATH of
    an app from there, is only this version: an update leaves it behind."""
    places = [each for each in os.get_exec_path() if not f"{each}/".startswith(NIX_STORE)]
    return shutil.which("twinfi-gtk", path=os.pathsep.join(places)) or "twinfi-gtk"


def login_entry(exe: Optional[str] = None) -> str:
    exe = exe or _lasting_app()
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Hotspot (twinfi)\n"
        "Comment=Show the hotspot in the system tray\n"
        f"Exec={desktop_exec_arg(exe)} --background\n"
        f"Icon={APP_ID}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def set_login_start(enabled: bool, path: Optional[Path] = None) -> None:
    """Add or remove the login autostart entry (raises OSError)."""
    path = path or login_entry_path()
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(login_entry(), encoding="utf-8")
    elif path.exists():
        path.unlink()


def gui_prefs_path(env: Mapping[str, str] = os.environ) -> Path:
    """Per-user settings of the GTK app (the hotspot's own settings are system-wide)."""
    config = env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".config")
    return Path(config) / "twinfi" / "gui.json"


# ── the setup guide ───────────────────────────────────────────────────────────

DEFAULT_SSID = "twinfi-hotspot"  # the CLI's: a name nobody has chosen


class GuideCard(NamedTuple):
    """What the Wi-Fi card can do, for the guide's first step."""

    icon: str
    title: str
    text: str
    can_host: bool
    disconnects: bool  # only with "Allow disconnecting Wi-Fi", or perhaps


def guide_card(detect: Optional[Detect]) -> GuideCard:
    """``detect`` None: the card couldn't be checked."""
    if detect is None:
        text = "You can go on: starting the hotspot shows whether it works."
        return GuideCard("dialog-question-symbolic", "Couldn't check your Wi-Fi card", text, True, True)
    mode = detect["verdict"]["mode"]
    if mode == "unsupported":
        text = "A USB Wi-Fi adapter can. See USB Adapters under Hardware in Settings for ones that work."
        return GuideCard("dialog-warning-symbolic", "This Wi-Fi card can't run a hotspot", text, False, False)
    if mode == "single":
        text = (
            "It can't stay on Wi-Fi meanwhile, so your Wi-Fi disconnects while the hotspot runs. "
            "Devices get internet if this computer has another connection, such as a cable."
        )
        return GuideCard("network-wireless-hotspot-symbolic", "Your Wi-Fi card can run a hotspot", text, True, True)
    warnings = detect["verdict"].get("warnings", [])
    if warnings:  # the start refuses unless the Wi-Fi moves or may drop
        text = " ".join(warnings[:2])
        return GuideCard("dialog-warning-symbolic", "Your Wi-Fi's channel can't host a hotspot", text, True, True)
    text = "It runs a hotspot and stays connected to Wi-Fi at the same time."
    return GuideCard("emblem-ok-symbolic", "Your Wi-Fi card is ready", text, True, False)


def guide_problem(ssid: str, password: str, keep: bool) -> Optional[str]:
    """What is wrong with the name or the password chosen; ``keep``: an empty one keeps the current one."""
    return validate.problem("ssid", ssid) or (None if keep and not password else validate.problem("password", password))


def wants_guide(data: Optional[Status], prefs: GuiPrefs) -> bool:
    """Is this someone who hasn't set up a hotspot, nor seen the guide?"""
    if not data or data["hotspot"] or prefs.get("guide_shown"):
        return False
    return data["config"]["ssid"] == DEFAULT_SSID and not data["config"]["configured"]


NEWS = Choices(
    [
        Choice("all", "Every device that joins"),
        Choice("new", "New devices only"),
        Choice("none", "Nothing"),
    ]
)


def news_choice(prefs: GuiPrefs) -> str:
    """Which of NEWS the user wants."""
    if not prefs.get("notify_joins", True):
        return "none"
    return "new" if prefs.get("notify_new_only") else "all"


def with_news(prefs: GuiPrefs, choice: str) -> GuiPrefs:
    return {**prefs, "notify_joins": choice != "none", "notify_new_only": choice == "new"}


class GuiPrefs(TypedDict, total=False):
    tray_hide_when_off: bool  # let the panel hide the tray icon while the hotspot is off
    notify_joins: bool  # give the news about devices (default: yes)
    notify_new_only: bool  # of the devices that join, only those never seen before (default: no)
    known_devices: List[str]  # MAC addresses seen on the hotspot
    guide_shown: bool  # the setup guide opened by itself once


def load_gui_prefs(path: Optional[Path] = None) -> GuiPrefs:
    """The saved settings; {} when there are none or the file is unreadable."""
    try:
        saved: object = json.loads((path or gui_prefs_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    prefs: GuiPrefs = {}
    if not isinstance(saved, dict):
        return prefs
    hide, notify, guide = (saved.get(key) for key in ("tray_hide_when_off", "notify_joins", "guide_shown"))
    new_only, known = saved.get("notify_new_only"), saved.get("known_devices")
    if isinstance(new_only, bool):
        prefs["notify_new_only"] = new_only
    if isinstance(known, list):
        prefs["known_devices"] = [mac for mac in known if isinstance(mac, str)]
    if isinstance(hide, bool):
        prefs["tray_hide_when_off"] = hide
    if isinstance(notify, bool):
        prefs["notify_joins"] = notify
    if isinstance(guide, bool):
        prefs["guide_shown"] = guide
    return prefs


def save_gui_prefs(prefs: GuiPrefs, path: Optional[Path] = None) -> None:
    """Write the settings (raises OSError)."""
    path = path or gui_prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f"{path.name}.new")  # a full disk must not cost the saved ones
    new.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    new.replace(path)
