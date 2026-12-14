"""Runtime record of the hotspot that is currently up.

Stored in /run (tmpfs), so it can never outlive a reboot. It is written once
the hotspot is fully up and removed once it is fully down; ``stop`` uses it to
undo exactly what ``start`` did. It holds no secrets and is world-readable so
unprivileged status readers (GUI, ``twinfi status``) can use it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional

from .core import fsutil, paths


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
    firewall: Dict[str, Any] = field(default_factory=dict)
    # p2p strategy: how wpa_supplicant was reached ("socket"/"dbus") and the
    # group's network (an id or a D-Bus object path), for stop
    p2p_backend: Optional[str] = None
    p2p_network: Optional[str] = None
    # nmcli strategies
    connection_id: Optional[str] = None
    # client management
    client_limits: Dict[str, Dict[str, int]] = field(default_factory=dict)  # mac -> {pref, kbps}
    blocked: List[str] = field(default_factory=list)
    allowed_macs: List[str] = field(default_factory=list)  # hostapd MAC allowlist; empty = none
    # Why it runs this way (method, channel, settings not honoured), for status and the GUI.
    notes: List[str] = field(default_factory=list)
    # "wpa2/wpa3": WPA3 devices use WPA3, the others WPA2; "wpa2": WPA2 only.
    security: str = "wpa2"
    # What `twinfi start` was given beyond the profile (--method, --interface,
    # --allow-disconnect), so a start after resume can repeat it.
    start_options: Dict[str, object] = field(default_factory=dict)
    # The profile it started from (None: started by an older version).
    profile: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> HotspotState:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def load() -> Optional[HotspotState]:
    try:
        data = json.loads(paths.STATE_PATH.read_text(encoding="utf-8"))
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


def save_join(ssid: str, password: str, hidden: bool) -> None:
    """What phones need to join the running network, readable by root only.

    The profile can change while the hotspot runs; sharing must show what is on the air.
    """
    paths.ensure_run_dir()
    data = {"ssid": ssid, "password": password, "hidden": hidden}
    fsutil.atomic_write(paths.JOIN_PATH, json.dumps(data, indent=2) + "\n", mode=0o600)


def load_join() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(paths.JOIN_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("ssid") or not data.get("password"):
        return None
    return {"ssid": str(data["ssid"]), "password": str(data["password"]), "hidden": bool(data.get("hidden"))}


def interface_exists(name: Optional[str]) -> bool:
    return name is not None and name != "" and (paths.SYSFS_NET / name).exists()
