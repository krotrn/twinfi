"""Complete, typed JSON documents (docs/json-output.md) for tests of the code that reads them.

Each is built from the CLI's own objects where there is one, so a new field
in the schema reaches these documents without editing them.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from twinfi_cli import __version__
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.schema import (
    AdListJson,
    AutostartJson,
    CapabilityJson,
    ClientJson,
    ConfigJson,
    Detect,
    DeviceGroup,
    GuestJson,
    HotspotJson,
    InterfaceJson,
    ScheduleJson,
    Settings,
    Status,
    StatusConfig,
    TunnelJson,
    VpnJson,
)
from twinfi_cli.state import HotspotState


def hotspot(
    *,
    ssid: str = "S",
    method: str = "hostapd",
    base_interface: str = "wlo1",
    channel: int = 6,
    band: str = "bg",
    subnet: Optional[str] = None,
    gateway: Optional[str] = None,
    blocked: Sequence[str] = (),
    notes: Sequence[str] = (),
    capped: Sequence[str] = (),
    paused: Sequence[str] = (),
    guest: Optional[GuestJson] = None,
    tied: bool = True,
    width: Optional[int] = None,
    profile: Optional[str] = None,
) -> HotspotJson:
    """``status.hotspot`` of a hotspot on ``base_interface``."""
    return HotspotState(
        method=method,
        base_interface=base_interface,
        ap_interface=f"{base_interface}_ap",
        ssid=ssid,
        channel=channel,
        band=band,
        same_channel_required=tied,
        width=width,
        profile=profile,
        subnet=subnet,
        gateway=gateway,
        blocked=list(blocked),
        notes=list(notes),
        capped=list(capped),
        paused={mac: 45056 + 3 * i for i, mac in enumerate(paused)},
        block_filters={},
        guest=guest,
    ).to_dict()


def client(
    mac: str,
    *,
    ip: str = "",
    hostname: str = "",
    name: str = "",
    guest: bool = False,
    person: Optional[str] = None,
    limit_kbps: Optional[int] = None,
    blocked: bool = False,
    download_bytes: Optional[int] = None,
    upload_bytes: Optional[int] = None,
    signal_dbm: Optional[int] = None,
    connected_seconds: Optional[int] = None,
    used_bytes: Optional[int] = None,
    capped: bool = False,
    cap_bytes: Optional[int] = None,
    cap_used_bytes: Optional[int] = None,
    paused: bool = False,
    screen_time_seconds: Optional[int] = None,
) -> ClientJson:
    return {
        "mac": mac,
        "ip": ip,
        "hostname": hostname,
        "name": name,
        "guest": guest,
        "person": person,
        "limit_kbps": limit_kbps,
        "blocked": blocked,
        "download_bytes": download_bytes,
        "upload_bytes": upload_bytes,
        "signal_dbm": signal_dbm,
        "connected_seconds": connected_seconds,
        "used_bytes": used_bytes,
        "capped": capped,
        "cap_bytes": cap_bytes,
        "cap_used_bytes": cap_used_bytes,
        "paused": paused,
        "screen_time_seconds": screen_time_seconds,
    }


def interface(name: str = "wlo1", connected_ssid: Optional[str] = None) -> InterfaceJson:
    return {
        "name": name,
        "mac": "00:11:22:33:44:55",
        "phy": "phy0",
        "type": "managed",
        "state": "UP",
        "connected_ssid": connected_ssid,
    }


def autostart(init: str = "unknown", enabled: Optional[bool] = None, running: Optional[bool] = None) -> AutostartJson:
    return {"init": init, "enabled": enabled, "running": running}


def status_config(
    *,
    active_profile: str = "default",
    profiles: Sequence[str] = ("default",),
    configured: bool = False,
    ssid: str = "twinfi",
    band: str = "auto",
    channel: str = "auto",
    width: str = "auto",
    method: str = "auto",
    security: str = "auto",
    metered: str = "auto",
    isolate: bool = False,
    ipv6: bool = False,
    idle_stop: Optional[int] = None,
    data_cap: Optional[int] = None,
    data_cap_period: str = "session",
    total_cap: Optional[int] = None,
    total_cap_action: str = "slow",
    allowed_macs: Optional[List[str]] = None,
    blocked_macs: Optional[List[str]] = None,
    client_limits: Optional[Dict[str, int]] = None,
    client_caps: Optional[Dict[str, int]] = None,
    paused_macs: Optional[List[str]] = None,
    client_downtime: Optional[Dict[str, str]] = None,
    client_screen_time: Optional[Dict[str, int]] = None,
    client_addresses: Optional[Dict[str, int]] = None,
    port_forwards: Optional[Dict[str, str]] = None,
    block_ads: bool = False,
    blocked_sites: Optional[List[str]] = None,
    client_blocked_sites: Optional[Dict[str, List[str]]] = None,
    device_groups: Optional[Dict[str, DeviceGroup]] = None,
    guest_passes: Optional[Dict[str, str]] = None,
    people: Optional[List[str]] = None,
    guest_ssid: Optional[str] = None,
    vpn: Optional[str] = None,
    vpn_devices: Optional[List[str]] = None,
    device_names: Optional[Dict[str, str]] = None,
) -> StatusConfig:
    """``status.config``: the active profile's settings, defaults unless given."""
    return {
        "active_profile": active_profile,
        "profiles": list(profiles),
        "configured": configured,
        "ssid": ssid,
        "band": band,
        "channel": channel,
        "width": width,
        "security": security,
        "metered": metered,
        "method": method,
        "interface": None,
        "hidden": False,
        "isolate": isolate,
        "ipv6": ipv6,
        "idle_stop": idle_stop,
        "data_cap": data_cap,
        "data_cap_period": data_cap_period,
        "total_cap": total_cap,
        "total_cap_action": total_cap_action,
        "allowed_macs": allowed_macs,
        "blocked_macs": blocked_macs,
        "client_limits": client_limits,
        "client_caps": client_caps,
        "paused_macs": paused_macs,
        "client_downtime": client_downtime,
        "client_screen_time": client_screen_time,
        "client_addresses": client_addresses,
        "port_forwards": port_forwards,
        "block_ads": block_ads,
        "blocked_sites": blocked_sites,
        "client_blocked_sites": client_blocked_sites,
        "device_groups": device_groups,
        "guest_passes": guest_passes,
        "people": people,
        "guest_ssid": guest_ssid,
        "vpn": vpn,
        "vpn_devices": vpn_devices,
        "device_names": dict(device_names or {}),
    }


def config_json(config: StatusConfig, password: Optional[str] = None) -> ConfigJson:
    """``twinfi config --json --show-password`` for the profile ``config`` shows."""
    settings: Settings = {
        "ssid": config["ssid"],
        "band": config["band"],
        "channel": config["channel"],
        "width": config["width"],
        "security": config["security"],
        "metered": config["metered"],
        "method": config["method"],
        "interface": config["interface"],
        "hidden": config["hidden"],
        "isolate": config["isolate"],
        "ipv6": config["ipv6"],
        "idle_stop": config["idle_stop"],
        "data_cap": config["data_cap"],
        "data_cap_period": config["data_cap_period"],
        "total_cap": config["total_cap"],
        "total_cap_action": config["total_cap_action"],
        "allowed_macs": config["allowed_macs"],
        "blocked_macs": config["blocked_macs"],
        "client_limits": config["client_limits"],
        "client_caps": config["client_caps"],
        "paused_macs": config["paused_macs"],
        "client_downtime": config["client_downtime"],
        "client_screen_time": config["client_screen_time"],
        "client_addresses": config["client_addresses"],
        "port_forwards": config["port_forwards"],
        "block_ads": config["block_ads"],
        "blocked_sites": config["blocked_sites"],
        "client_blocked_sites": config["client_blocked_sites"],
        "device_groups": config["device_groups"],
        "guest_passes": config["guest_passes"],
        "people": config["people"],
        "guest_ssid": config["guest_ssid"],
        "vpn": config["vpn"],
        "vpn_devices": config["vpn_devices"],
    }
    return {
        "active_profile": config["active_profile"],
        "profiles": config["profiles"],
        "settings": settings,
        "password": password,
    }


def status(
    *,
    hotspot: Optional[HotspotJson] = None,
    clients: Sequence[ClientJson] = (),
    idle_stop_at: Optional[str] = None,
    data_used_bytes: Optional[int] = None,
    total_cap_bytes: Optional[int] = None,
    total_cap_used_bytes: Optional[int] = None,
    ad_list: Optional[AdListJson] = None,
    vpn: Optional[VpnJson] = None,
    vpns: Sequence[TunnelJson] = (),
    interfaces: Sequence[InterfaceJson] = (),
    autostart: Optional[AutostartJson] = None,
    without_asking: bool = False,
    schedule: ScheduleJson = None,
    config: Optional[StatusConfig] = None,
    stale: bool = False,
    settings_lost: bool = False,
    version: str = __version__,
) -> Status:
    """``twinfi status --json``: on with ``hotspot``, else off."""
    return {
        "version": version,
        "active": hotspot is not None,
        "stale": stale,
        "settings_lost": settings_lost,
        "hotspot": hotspot,
        "clients": list(clients),
        "idle_stop_at": idle_stop_at,
        "data_used_bytes": data_used_bytes,
        "total_cap_bytes": total_cap_bytes,
        "total_cap_used_bytes": total_cap_used_bytes,
        "ad_list": ad_list,
        "vpn": vpn,
        "vpns": list(vpns),
        "interfaces": list(interfaces),
        "autostart": autostart if autostart is not None else _unknown_autostart(),
        "without_asking": without_asking,
        "schedule": schedule,
        "config": config if config is not None else status_config(),
    }


def vpn(devices: Optional[List[str]] = None, up: bool = True) -> VpnJson:
    """``status.vpn``."""
    return {
        "setting": "auto",
        "devices": devices,
        "state": "on" if up else "down",
        "interface": "wg0" if up else None,
        "dns": ["10.0.0.1"] if up else [],
        "problem": None if up else "No VPN is up.",
        "hint": None,
    }


def _unknown_autostart() -> AutostartJson:
    return autostart()


def capability(
    *,
    supports_ap: bool = True,
    ap_sta: bool = True,
    same_channel_required: bool = True,
    ap_frequencies: Sequence[int] = (2437,),
    guest_network: bool = True,
    driver: str = "iwlwifi",
    chipset: str = "Intel",
) -> CapabilityJson:
    """``detect.capability`` of wlo1."""
    return HardwareCapability(
        "wlo1",
        "phy0",
        supports_ap,
        True,
        ap_sta,
        same_channel_required,
        1 if same_channel_required else 2,
        driver=driver,
        chipset=chipset,
        ap_frequencies=list(ap_frequencies),
        guest_network=guest_network,
    ).to_dict()


def detect(cap: Optional[CapabilityJson] = None, methods: Optional[Dict[str, str]] = None) -> Detect:
    """``twinfi detect --json`` for ``cap``, with each method's readiness."""
    cap = cap if cap is not None else capability()
    mode = "unsupported" if not cap["supports_ap"] else "ap+sta" if cap["ap_sta"] else "single"
    return {
        "interfaces": [interface()],
        "target_interface": cap["interface"],
        "capability": cap,
        "methods": methods if methods is not None else {"hostapd": "ready", "nmcli": "ready"},
        "verdict": {"level": "ok", "mode": mode, "messages": [], "next": "sudo twinfi start"},
    }
