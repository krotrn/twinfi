"""What makes the hotspot slow, worst first, each with what to do about it (`twinfi why-slow`).

:func:`look` asks the radio and the settings; :func:`findings` is pure. Only :func:`measure`, when
asked for, sends anything over the internet; without it, a slow connection is only ever what's left.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..core import paths, shell
from ..core.errors import SetupError
from ..hw import capability, interfaces
from ..net import channels, clients, nm, speed
from ..net.channels import Channel
from ..net.strategies.base import HELD_BACK_NOTE
from ..schema import ClientJson, Finding, HotspotJson, SpeedJson, Status
from ..state import HotspotState

WEAK_DBM = -70  # below it, the radio falls back to slow rates
BAD_DBM = -80
LOUD = 40  # a neighbour with at least this signal (%) takes turns with the hotspot
CROWDED = 4  # so many loud neighbours
CLEARLY = 0.7  # one speed is slower than another if it is less than this share of it
SLOW_LINK = 5.0  # Mbit/s, slow whatever the internet connection gives
MAX_MEASURED = 5  # devices, one after the other
RESTART = "The settings are saved: restart the hotspot to use them."


@dataclass(frozen=True)
class Neighbour:
    ssid: str
    channel: Channel
    signal: int  # 0 to 100
    joined: bool  # this computer is connected to it


@dataclass
class Facts:
    status: Status
    hotspot: HotspotJson
    uplink: str = ""  # the interface this computer's internet comes in on; "" if none
    wifi: Dict[str, interfaces.StaLink] = field(default_factory=dict)  # the Wi-Fi connections, by interface
    neighbours: List[Neighbour] = field(default_factory=list)
    card: Optional[capability.HardwareCapability] = None
    speed: Optional[SpeedJson] = None

    @property
    def tied(self) -> Optional[interfaces.StaLink]:
        """The Wi-Fi connection whose channel the hotspot has to share, if it does."""
        return self.wifi.get(self.hotspot["base_interface"]) if self.hotspot["same_channel_required"] else None

    @property
    def own_settings(self) -> bool:
        """Does the hotspot run the active profile, whose settings the status has?"""
        return self.hotspot["profile"] in (None, self.status["config"]["active_profile"])


def look(status: Status) -> Optional[Facts]:
    """What is needed to tell; None while no hotspot runs."""
    hotspot = status["hotspot"]
    if hotspot is None:
        return None
    links = {i["name"]: interfaces.sta_link(i["name"]) for i in status["interfaces"] if i["type"] == "managed"}
    base = hotspot["base_interface"]
    return Facts(
        status,
        hotspot,
        uplink=default_interface(shell.out(["ip", "-4", "route", "show", "default"])),
        wifi={name: link for name, link in links.items() if link},
        neighbours=parse_scan(nm.scan_names(base)),
        card=capability.probe(base),
    )


def measure(live: HotspotState, status: Status, device: Optional[str] = None) -> SpeedJson:
    """Measure the internet connection, and the hotspot's Wi-Fi to ``device`` (a MAC) or the first few."""
    found: SpeedJson = {"internet_mbps": None, "devices": {}, "problem": None}
    try:
        found["internet_mbps"] = speed.internet(nm.computer_metered())
    except SetupError as exc:
        found["problem"] = exc.message
    chosen = [c for c in status["clients"] if c["ip"] and not c["paused"] and device in (None, c["mac"])]
    room = _room(status["total_cap_bytes"], status["total_cap_used_bytes"])
    if room is not None:
        chosen = chosen[: room // speed.DEVICE_BYTES]
    for client in chosen[:MAX_MEASURED]:
        room = _room(client["cap_bytes"], client["cap_used_bytes"])
        if room is not None and room < speed.DEVICE_BYTES:
            continue  # measuring would slow it, or soon
        rate = speed.device(client["ip"], lambda mac=client["mac"]: clients.sent_to(live, mac))  # type: ignore[misc]
        if rate is not None:
            found["devices"][client["mac"]] = rate
    return found


def _room(cap: Optional[int], used: Optional[int]) -> Optional[int]:
    """The bytes measuring may use: half of what a data cap leaves; None without a cap."""
    return None if cap is None else max(cap - (used or 0), 0) // 2


def default_interface(routes: str) -> str:
    """The network card of the best default route in ``ip route show default``: a VPN's own
    interface, which can come before it, sends its packets through one too."""
    found = []
    for line in routes.splitlines():
        device, metric = re.search(r" dev (\S+)", line), re.search(r" metric (\d+)", line)
        if device and (paths.SYSFS_NET / device.group(1) / "device").exists():
            found.append((int(metric.group(1)) if metric else 0, device.group(1)))
    return min(found)[1] if found else ""


def parse_scan(text: str) -> List[Neighbour]:
    """The networks in ``nmcli -t -f IN-USE,FREQ,SIGNAL,SSID device wifi list``."""
    found = []
    for line in text.splitlines():
        parts = line.split(":", 3)  # the name comes last: it may have a ":" in it, written "\:"
        freq = parts[1].split()[0] if len(parts) == 4 and parts[1].strip() else ""
        channel = channels.from_freq(int(freq)) if freq.isdecimal() else None
        if channel is not None and parts[2].isdecimal():
            ssid = re.sub(r"\\(.)", r"\1", parts[3])
            found.append(Neighbour(ssid, channel, int(parts[2]), parts[0].strip() == "*"))
    return found


def findings(facts: Facts, device: Optional[str] = None) -> List[Finding]:
    """What slows the hotspot, or with ``device`` (a MAC) that one, most telling first."""
    found = [
        *_slowed_devices(facts),
        *_measured(facts, device),
        *_connection(facts),
        *_weak_devices(facts),
        *_radio(facts),
    ]
    return [f for f in found if device is None or f["device"] in (None, device)]


def _name(client: ClientJson) -> str:
    return client["name"] or client["hostname"] or client["mac"]


def _slowed_devices(facts: Facts) -> List[Finding]:
    """What someone set."""
    found: List[Finding] = []
    status = facts.status
    total, used = status["total_cap_bytes"], status["total_cap_used_bytes"]
    all_capped = bool(total and used is not None and used >= total and facts.hotspot["capped"])
    if all_capped:
        found.append(
            _finding(
                "data-cap",
                "The devices passed their total data cap",
                "All are slowed until the count starts again.",
                "Raise the total data cap, or turn it off.",
            )
        )
    for client in status["clients"]:
        name, limit = _name(client), client["limit_kbps"]
        if client["paused"]:
            found.append(
                _finding(
                    "paused",
                    f"{name} has no internet now",
                    "It is paused, in its downtime, or its screen time is used up.",
                    "Resume it, or change those times.",
                    client,
                )
            )
        elif client["capped"]:
            if all_capped:
                continue  # its speed limit is the cap's
            found.append(
                _finding(
                    "data-cap",
                    f"{name} passed its data cap",
                    "It is slowed until the count starts again.",
                    "Raise the data cap, or give this device one of its own.",
                    client,
                )
            )
        elif limit:
            found.append(
                _finding(
                    "limit",
                    f"{name} has a speed limit",
                    f"It gets {limit / 1000:g} Mbit/s at most, in each direction.",
                    "Raise the limit, or remove it.",
                    client,
                )
            )
    return found


def _measured(facts: Facts, device: Optional[str]) -> List[Finding]:
    """Which part is the slow one: the internet connection, or the Wi-Fi to a device."""
    if facts.speed is None:
        return []
    internet = facts.speed["internet_mbps"]
    rates = {mac: rate for mac, rate in facts.speed["devices"].items() if device in (None, mac)}
    found = []
    if internet is None:
        found.append(
            _finding(
                "no-speed",
                "The internet connection could not be measured",
                f"{facts.speed['problem']}.",
                "See if a website opens on this computer. If not, the hotspot has no internet to pass on.",
            )
        )
    elif rates and internet < CLEARLY * max(rates.values()):
        wifi = facts.uplink in facts.wifi
        fix = "Move this computer closer to the router, or connect it with a cable. " if wifi else ""
        found.append(
            _finding(
                "slow-internet",
                "The internet connection is the slow part",
                f"It gives this computer {internet:g} Mbit/s now; the hotspot could pass on "
                f"{max(rates.values()):g} Mbit/s.",
                f"{fix}If the router itself gets no more, no setting of the hotspot helps.",
            )
        )
    gives = f"; the internet connection gives {internet:g} Mbit/s" if internet is not None else ""
    for client in facts.status["clients"]:
        rate = rates.get(client["mac"])
        slow = SLOW_LINK if internet is None else CLEARLY * internet
        if rate is None or client["limit_kbps"] or client["capped"] or rate >= slow:
            continue  # what limits it is among the findings already
        found.append(
            _finding(
                "slow-link",
                f"The Wi-Fi to {_name(client)} is the slow part",
                f"It gets {rate:g} Mbit/s from the hotspot{gives}.",
                "Bring it closer to this computer, and see the causes below, if any.",
                client,
            )
        )
    return found


def _connection(facts: Facts) -> List[Finding]:
    """This computer's own Wi-Fi, if its internet comes over it."""
    link = facts.wifi.get(facts.uplink)
    if link is None:
        return []
    found, network = [], link.ssid or "its Wi-Fi"
    if link.signal_dbm is not None and link.signal_dbm <= WEAK_DBM:
        found.append(
            _finding(
                "weak-wifi",
                "This computer's own Wi-Fi is weak",
                f"It hears {network} at {link.signal_dbm} dBm, and every device's internet passes through it.",
                "Move this computer closer to the router, or connect it with a cable.",
            )
        )
    if facts.uplink == facts.hotspot["base_interface"]:
        found.append(
            _finding(
                "shared-radio",
                "One Wi-Fi card does two jobs",
                f"It receives everything from {network} and sends it again to the devices, "
                "so they get about half the speed at best.",
                "Connect this computer to the router with a cable, or add a USB Wi-Fi adapter for one of the two.",
            )
        )
    return found


def _weak_devices(facts: Facts) -> List[Finding]:
    found = []
    for client in facts.status["clients"]:
        signal = client["signal_dbm"]
        if signal is not None and signal <= WEAK_DBM:
            how = "barely reaches" if signal <= BAD_DBM else "is far from"
            found.append(
                _finding(
                    "weak-device",
                    f"{_name(client)} {how} this computer",
                    f"Its signal is {signal} dBm. A device this weak also takes airtime from the others.",
                    "Bring it closer, or move what stands between the two.",
                    client,
                )
            )
    return found


def _radio(facts: Facts) -> List[Finding]:
    """The band, the channel and how fast it is used."""
    band = _band(facts) if facts.hotspot["band"] == "bg" else None
    return [f for f in (band, _held_back(facts), _crowded(facts)) if f]


def _band(facts: Facts) -> Optional[Finding]:
    title, about = "The hotspot is on 2.4 GHz", "That band is slower than 5 GHz, and shared with more networks."
    usable = channels.allowed_channels(facts.card.ap_frequencies) if facts.card else None
    if facts.tied is not None:
        name = facts.tied.ssid
        others = [n.channel for n in facts.neighbours if n.ssid == name and n.channel.band == "a"]
        if not any(channels.hosting_problem(channel, usable) is None for channel in others):
            return None  # nowhere to go, or not with a hotspot
        return _finding(
            "band",
            title,
            f"{about} It has to follow this computer's Wi-Fi there.",
            f"{name} is on 5 GHz too: connect this computer to that, then restart the hotspot.",
        )
    if facts.card is None or not channels.hosts_on(facts.card.ap_frequencies, "a"):
        return None
    config = facts.status["config"]
    if facts.own_settings and config["band"] == "a":
        return _finding("band", title, about, RESTART)
    settings = {"band": "a"}
    if config["channel"] != "auto":
        settings["channel"] = "auto"  # the one set may be a 2.4 GHz one
    return _finding(
        "band",
        title,
        about,
        "Use the 5 GHz band. Devices that only know 2.4 GHz can't join then.",
        settings=settings if facts.own_settings else None,
    )


def _held_back(facts: Facts) -> Optional[Finding]:
    """The card may do better than the settings the start chose to be safe."""
    if HELD_BACK_NOTE not in facts.hotspot["notes"] or facts.hotspot["p2p_backend"] == "dbus":
        return None  # over D-Bus there's nothing to choose
    title = "The fastest settings are off"
    about = "This card may do a wider channel or a newer Wi-Fi, but that isn't tested on this setup yet."
    if facts.own_settings and facts.status["config"]["width"] == "wide":
        return _finding("width", title, about, RESTART)
    return _finding(
        "width",
        title,
        about,
        "Try them. If the connection drops then, go back to automatic.",
        settings={"width": "wide"} if facts.own_settings else None,
    )


def _crowding(facts: Facts, channel: Channel) -> int:
    """How many loud networks of others are on ``channel``, or too near it."""
    guest = facts.hotspot.get("guest")
    ours = (facts.hotspot["ssid"], guest["ssid"] if guest else None)
    return sum(
        n.signal >= LOUD and not n.joined and n.ssid not in ours and channels.disturbs(n.channel, channel)
        for n in facts.neighbours
    )


def _crowded(facts: Facts) -> Optional[Finding]:
    now = Channel(facts.hotspot["channel"], facts.hotspot["band"])
    count = _crowding(facts, now)
    if count < CROWDED:
        return None
    title = f"Channel {now.number} is crowded"
    about = f"{count} other networks nearby are strong on it, and they all take turns."
    if facts.tied is not None:
        fix = "The hotspot has to follow this computer's Wi-Fi: choose another channel in the router's settings."
        return _finding("crowded", title, about, fix)
    best = _quieter(facts, now, count)
    if best is None:
        return None  # nothing to be done
    if not facts.own_settings:
        fix = f"Channel {best} is quieter. To change it, make the profile this hotspot runs the active one."
        return _finding("crowded", title, about, fix)
    # "auto" would stay on the Wi-Fi's channel here, where a Wi-Fi Direct hotspot goes by choice.
    link = facts.wifi.get(facts.hotspot["base_interface"])
    follows = facts.hotspot["method"] == "p2p" and link is not None and link.freq == now.freq
    wanted = str(best) if follows else "auto"
    if facts.status["config"]["channel"] == wanted:
        return _finding("crowded", title, about, f"{RESTART} Channel {best} is quieter now.")
    return _finding("crowded", title, about, f"Channel {best} is quieter: use that.", settings={"channel": wanted})


def _quieter(facts: Facts, now: Channel, count: int) -> Optional[int]:
    """The channel of the same band the hotspot would do best on, if fewer than ``count`` crowd it."""
    usable = channels.allowed_channels(facts.card.ap_frequencies) if facts.card else None
    numbers = frozenset(c.number for c in usable if c.band == now.band) if usable is not None else None
    heard = [(n.channel.number, n.signal) for n in facts.neighbours if n.channel.band == now.band]
    best = channels.least_congested(now.band, heard, numbers)
    return best if best is not None and _crowding(facts, Channel(best, now.band)) < count else None


def _finding(
    cause: str,
    title: str,
    detail: str,
    fix: str,
    client: Optional[ClientJson] = None,
    settings: Optional[Dict[str, str]] = None,
) -> Finding:
    return {
        "cause": cause,
        "title": title,
        "detail": detail,
        "fix": fix,
        "device": client["mac"] if client else None,
        "settings": settings or {},
    }
