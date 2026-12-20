"""Runtime record of the hotspot that is currently up.

Stored in /run (tmpfs), so it can never outlive a reboot. It is written once
the hotspot is fully up and removed once it is fully down; ``stop`` uses it to
undo exactly what ``start`` did. It holds no secrets and is world-readable so
unprivileged status readers (GUI, ``twinfi status``) can use it.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Dict, List, Optional, cast

from .core import fsutil, paths
from .schema import (
    CapDay,
    FirewallRecord,
    HotspotJson,
    Join,
    LimitRecord,
    ResumeOptions,
    UsageRecord,
    conforms,
    problems,
)


@dataclass
class HotspotState:
    method: str  # strategy name, see net.strategies
    base_interface: str
    ap_interface: str
    ssid: str
    channel: int
    band: str
    same_channel_required: bool
    sta_ssid_at_start: Optional[str] = None
    started_at: str = ""
    width: Optional[int] = None  # channel width in MHz, as the driver reports it
    fast: bool = False  # uses more than the plain 20 MHz settings
    # hostapd and p2p strategies
    subnet: Optional[str] = None
    gateway: Optional[str] = None
    supervisor: Optional[str] = None
    firewall: FirewallRecord = field(default_factory=FirewallRecord)
    # p2p strategy: how wpa_supplicant was reached ("socket"/"dbus") and the
    # group's network (an id or a D-Bus object path), for stop
    p2p_backend: Optional[str] = None
    p2p_network: Optional[str] = None
    # nmcli strategies
    connection_id: Optional[str] = None
    # client management
    client_limits: Dict[str, LimitRecord] = field(default_factory=dict)  # mac -> {pref, kbps}
    blocked: List[str] = field(default_factory=list)
    allowed_macs: List[str] = field(default_factory=list)  # hostapd MAC allowlist; empty = none
    # Why it runs this way (method, channel, settings not honoured), for status and the GUI.
    notes: List[str] = field(default_factory=list)
    # "wpa2/wpa3": WPA3 devices use WPA3, the others WPA2; "wpa2": WPA2 only.
    security: str = "wpa2"
    # What `twinfi start` was given beyond the profile (--method, --interface,
    # --allow-disconnect), so a start after resume can repeat it.
    start_options: ResumeOptions = field(default_factory=ResumeOptions)
    # The profile it started from (None: started by an older version).
    profile: Optional[str] = None
    # Android devices are told the connection is metered (the profile's metered setting).
    metered: bool = False
    # Devices can't reach each other (the profile's isolate setting).
    isolated: bool = False
    # Devices slowed for passing the profile's data_cap (see services.live.apply_data_cap).
    capped: List[str] = field(default_factory=list)

    def to_dict(self) -> HotspotJson:
        """A copy as a document; tests/unit/test_schema.py checks every field is here."""
        document: HotspotJson = {
            "method": self.method,
            "base_interface": self.base_interface,
            "ap_interface": self.ap_interface,
            "ssid": self.ssid,
            "channel": self.channel,
            "band": self.band,
            "same_channel_required": self.same_channel_required,
            "sta_ssid_at_start": self.sta_ssid_at_start,
            "started_at": self.started_at,
            "width": self.width,
            "fast": self.fast,
            "subnet": self.subnet,
            "gateway": self.gateway,
            "supervisor": self.supervisor,
            "firewall": self.firewall,
            "p2p_backend": self.p2p_backend,
            "p2p_network": self.p2p_network,
            "connection_id": self.connection_id,
            "client_limits": self.client_limits,
            "blocked": self.blocked,
            "allowed_macs": self.allowed_macs,
            "notes": self.notes,
            "security": self.security,
            "start_options": self.start_options,
            "profile": self.profile,
            "metered": self.metered,
            "isolated": self.isolated,
            "capped": self.capped,
        }
        return copy.deepcopy(document)

    @classmethod
    def from_dict(cls, data: object) -> HotspotState:
        """From :meth:`to_dict` output read back from the state file.

        A file from another version may lack fields (they get their defaults) or
        have others (ignored). ValueError if a field has the wrong type, TypeError
        if a required one is missing.
        """
        if not isinstance(data, dict):
            raise ValueError("The hotspot state is not an object.")
        known: Dict[str, object] = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        found = problems(known, HotspotJson, strict=False)
        if found:
            raise ValueError(f"Unexpected hotspot state: {'; '.join(found)}")
        return cls(**cast(HotspotJson, known))


def load() -> Optional[HotspotState]:
    try:
        data: object = json.loads(paths.STATE_PATH.read_text(encoding="utf-8"))
        return HotspotState.from_dict(data)
    except (FileNotFoundError, PermissionError):
        return None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def save(state: HotspotState) -> None:
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.STATE_PATH, json.dumps(state.to_dict(), indent=2) + "\n", mode=0o644)


def clear() -> None:
    fsutil.remove(paths.STATE_PATH)
    fsutil.remove(paths.JOIN_PATH)
    fsutil.remove(paths.IDLE_SINCE)
    fsutil.remove(paths.USAGE)
    fsutil.remove(paths.CAP_DAY)


def save_idle_since(when: datetime) -> None:
    """Since when the running hotspot has had no device (the watcher, for idle_stop)."""
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.IDLE_SINCE, when.isoformat() + "\n", mode=0o644)


def load_idle_since() -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(paths.IDLE_SINCE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return when if when.tzinfo is not None else None


def save_usage(usage: Dict[str, UsageRecord]) -> None:
    """What each device used since the start (the watcher, for data_cap and `twinfi status`)."""
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.USAGE, json.dumps(usage, indent=2, sort_keys=True) + "\n", mode=0o644)


def load_usage() -> Dict[str, UsageRecord]:
    """The watcher's records by MAC; {} without a watcher, or if they're unreadable."""
    try:
        data: object = json.loads(paths.USAGE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    records: Dict[str, object] = {str(k): v for k, v in data.items()}
    return {mac: record for mac, record in records.items() if conforms(record, UsageRecord)}


def save_cap_day(day: CapDay) -> None:
    """Where the day data_cap_period=daily counts from began (the watcher)."""
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.CAP_DAY, json.dumps(day, indent=2, sort_keys=True) + "\n", mode=0o644)


def load_cap_day() -> Optional[CapDay]:
    """The watcher's record of the day's start; None without one, or if it's unreadable."""
    try:
        data: object = json.loads(paths.CAP_DAY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if conforms(data, CapDay) else None


def save_join(ssid: str, password: str, hidden: bool) -> None:
    """What phones need to join the running network, readable by root only.

    The profile can change while the hotspot runs; sharing must show what is on the air.
    """
    paths.ensure_run_dir()
    data = {"ssid": ssid, "password": password, "hidden": hidden}
    fsutil.atomic_write(paths.JOIN_PATH, json.dumps(data, indent=2) + "\n", mode=0o600)


def load_join() -> Optional[Join]:
    try:
        data: object = json.loads(paths.JOIN_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("ssid") or not data.get("password"):
        return None
    return {"ssid": str(data["ssid"]), "password": str(data["password"]), "hidden": bool(data.get("hidden"))}


def interface_exists(name: Optional[str]) -> bool:
    return name is not None and name != "" and (paths.SYSFS_NET / name).exists()
