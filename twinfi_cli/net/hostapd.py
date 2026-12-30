"""hostapd configuration rendering and control-socket helpers."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional

from ..core import fsutil, paths, selinux, shell
from .channels import Channel
from .radio import BASIC, RadioMode


@dataclass
class Network:
    """What can change while hostapd runs (:func:`with_network`)."""

    ssid: str
    password: str
    hidden: bool = False
    accept_file: Optional[str] = None  # set: only the MACs listed there may join
    deny_file: Optional[str] = None  # set: the MACs listed there may not join
    wpa3: bool = False  # also offer WPA3 (SAE) next to WPA2, for devices that support it
    psk_file: Optional[str] = None  # people's own keys (write_psks); not with wpa3, which can't tell them apart


@dataclass
class HostapdConfig:
    interface: str
    channel: Channel
    country: Optional[str]
    ctrl_dir: str
    network: Network
    mode: RadioMode = BASIC
    isolate: bool = False  # don't pass frames between devices


def can_offer_wpa3(password: str) -> bool:
    """WPA3 (SAE) works from the passphrase; a raw 64-hex-digit WPA2 key can't be used for it."""
    return len(password) != 64


def _speed_lines(mode: RadioMode) -> List[str]:
    """Channel width, short guard interval and Wi-Fi 6."""
    ht = {1: "[HT40+]", -1: "[HT40-]"}.get(mode.secondary, "")
    ht += "".join(f"[SHORT-GI-{w}]" for w in mode.short_gi if w <= 40)
    lines = [f"ht_capab={ht}"] if ht else []
    if mode.width == 80:
        if 80 in mode.short_gi:
            lines.append("vht_capab=[SHORT-GI-80]")
        lines += ["vht_oper_chwidth=1", f"vht_oper_centr_freq_seg0_idx={mode.center}"]
    if mode.ax:
        lines.append("ieee80211ax=1")
        if mode.width == 80:
            lines += ["he_oper_chwidth=1", f"he_oper_centr_freq_seg0_idx={mode.center}"]
    return lines


def render(cfg: HostapdConfig) -> str:
    """hostapd.conf text. Pure function so the output is unit-testable."""
    return "\n".join([*_radio_lines(cfg), *_network_lines(cfg.network)]) + "\n"


def _radio_lines(cfg: HostapdConfig) -> List[str]:
    """What only a start can change: the interface, the channel and the speed; and isolate, which has
    firewall rules too."""
    hw_mode = "a" if cfg.channel.band == "a" else "g"
    lines = [
        f"interface={cfg.interface}",
        "driver=nl80211",
        f"ctrl_interface={cfg.ctrl_dir}",
        "ctrl_interface_group=0",
        f"hw_mode={hw_mode}",
        f"channel={cfg.channel.number}",
        # 802.11n/ac + WMM: without these clients are stuck at legacy 54 Mbps.
        "ieee80211n=1",
        "wmm_enabled=1",
    ]
    if hw_mode == "a":
        lines.append("ieee80211ac=1")
    lines += _speed_lines(cfg.mode)
    if cfg.country:
        # Without a country code the world domain marks most 5 GHz channels no-IR.
        lines += [f"country_code={cfg.country}", "ieee80211d=1"]
    if cfg.isolate:
        lines.append("ap_isolate=1")  # devices reach the gateway, not each other
    return lines


def _network_lines(cfg: Network) -> List[str]:
    """What a running hostapd takes from its config when told to read it again: the network's name,
    its passwords and who may join."""
    psk_line = f"wpa_psk={cfg.password.lower()}" if len(cfg.password) == 64 else f"wpa_passphrase={cfg.password}"
    lines = [
        # Hex-encoded SSID: no escaping pitfalls for any byte the user picked.
        f"ssid2={cfg.ssid.encode('utf-8').hex()}",
        "utf8_ssid=1",
        "auth_algs=1",
        # 1: beacons carry an empty SSID; clients must know the name to join.
        f"ignore_broadcast_ssid={1 if cfg.hidden else 0}",
    ]
    if cfg.accept_file:
        lines += ["macaddr_acl=1", f"accept_mac_file={cfg.accept_file}"]
    else:
        lines.append("macaddr_acl=0")
    if cfg.deny_file:
        lines.append(f"deny_mac_file={cfg.deny_file}")
    lines += ["wpa=2", "rsn_pairwise=CCMP", psk_line]
    if cfg.psk_file:
        lines.append(f"wpa_psk_file={cfg.psk_file}")
    if cfg.wpa3 and can_offer_wpa3(cfg.password):
        # WPA2/WPA3 transition mode: WPA3 devices use SAE with protected management
        # frames, which it requires; older devices keep using WPA2 and may skip them.
        lines += ["wpa_key_mgmt=WPA-PSK SAE", "ieee80211w=1", "sae_require_mfp=1"]
    else:
        lines.append("wpa_key_mgmt=WPA-PSK")
    return lines


# Every option _network_lines writes.
_NETWORK_OPTIONS = {
    "ssid2",
    "utf8_ssid",
    "auth_algs",
    "ignore_broadcast_ssid",
    "macaddr_acl",
    "accept_mac_file",
    "deny_mac_file",
    "wpa",
    "rsn_pairwise",
    "wpa_psk",
    "wpa_passphrase",
    "wpa_psk_file",
    "wpa_key_mgmt",
    "ieee80211w",
    "sae_require_mfp",
}


def with_network(conf: str, network: Network) -> str:
    """``conf``, a hostapd.conf that :func:`render` wrote, for another ``network`` on the same radio."""
    kept = [line for line in conf.splitlines() if line.partition("=")[0] not in _NETWORK_OPTIONS]
    return "\n".join([*kept, *_network_lines(network)]) + "\n"


def _key(ssid: str, password: str) -> str:
    """The WPA2 key of a password: in hostapd's file, unlike a password, it needs no escaping."""
    if len(password) == 64:
        return password.lower()
    return hashlib.pbkdf2_hmac("sha1", password.encode(), ssid.encode(), 4096, 32).hex()


def _key_id(name: str) -> str:
    """What hostapd calls the key of ``name``: one short word, whatever the name."""
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def write_psks(ssid: str, password: str, people: Mapping[str, str]) -> None:
    """The keys of ``people`` (name -> password), for any device; hostapd says which one a device used."""
    lines = [f"keyid={_key_id(name)} 00:00:00:00:00:00 {_key(ssid, own)}" for name, own in people.items()]
    if len(password) == 64:  # hostapd forgets a raw key of its config when it reads this file again
        lines.append(f"00:00:00:00:00:00 {password.lower()}")
    fsutil.atomic_write(paths.HOSTAPD_PSKS, "".join(f"{line}\n" for line in lines), mode=0o600, label=selinux.HOSTAPD)


def takes_people() -> bool:
    """Does the running hostapd read :data:`paths.HOSTAPD_PSKS`?"""
    try:
        return "\nwpa_psk_file=" in paths.HOSTAPD_CONF.read_text(encoding="utf-8")
    except OSError:
        return False


def reload_psks(ap_iface: str) -> bool:
    """Read the keys again; hostapd disconnects the devices whose key is gone, and only those."""
    return _ok(_cli(ap_iface, "reload_wpa_psk"))


def people_connected(ap_iface: str, names: Iterable[str]) -> Dict[str, str]:
    """MAC -> whose password it joined with, of those who used one of ``names``."""
    owners = {_key_id(name): name for name in names}
    found: Dict[str, str] = {}
    mac = ""
    for line in _cli(ap_iface, "all_sta").stdout.splitlines():
        if len(line.strip()) == 17 and line.count(":") == 5:
            mac = line.strip().lower()
        elif line.startswith("keyid=") and line[6:].strip() in owners:
            found[mac] = owners[line[6:].strip()]
    return found


def _client_dir() -> Path:
    """Where hostapd_cli makes its socket. A directory of its own, as what is made in one gets its SELinux
    label: a confined hostapd can't answer on a socket with that of twinfi's other files."""
    try:
        paths.HOSTAPD_CLIENT_DIR.mkdir(mode=0o700)
        selinux.label(paths.HOSTAPD_CLIENT_DIR, selinux.HOSTAPD)
    except FileExistsError:
        pass  # made, and labelled, by an earlier call
    except OSError:
        return paths.RUN_DIR
    return paths.HOSTAPD_CLIENT_DIR


def _cli(ap_iface: str, *args: str) -> shell.Result:
    # -s: where hostapd answers. By default in /tmp, but twinfi.service has a /tmp of its own.
    where = ["-s", str(_client_dir()), "-p", str(paths.HOSTAPD_CTRL_DIR)]
    return shell.run(["hostapd_cli", *where, "-i", ap_iface, *args])


def _ok(result: shell.Result) -> bool:
    return result.ok and "FAIL" not in result.stdout.upper()


def parse_state(text: str) -> Optional[str]:
    for line in text.splitlines():
        if line.startswith("state="):
            return line.split("=", 1)[1].strip()
    return None


def parse_channel(text: str) -> Optional[int]:
    for line in text.splitlines():
        if line.startswith("channel="):
            value = line.split("=", 1)[1].strip()
            return int(value) if value.isdigit() else None
    return None


def current_channel(ap_iface: str) -> Optional[int]:
    return parse_channel(_cli(ap_iface, "status").stdout)


def wait_enabled(ap_iface: str, timeout: float = 10.0, alive: Optional[Callable[[], bool]] = None) -> bool:
    """Wait until hostapd reports ``state=ENABLED`` (it is beaconing).

    With ``alive``, give up as soon as it says hostapd has exited.
    """
    deadline = time.monotonic() + timeout
    while True:
        if parse_state(_cli(ap_iface, "status").stdout) == "ENABLED":
            return True
        if time.monotonic() >= deadline or (alive is not None and not alive()):
            return False
        time.sleep(0.5)


def wait_denied(ap_iface: str, mac: str, timeout: float = 5.0) -> bool:
    """Wait until ``mac`` is on the running hostapd's deny list."""
    deadline = time.monotonic() + timeout
    while mac not in _cli(ap_iface, "deny_acl", "SHOW").stdout.lower():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def parse_all_sta(text: str) -> List[str]:
    """Station MACs from ``hostapd_cli all_sta`` output."""
    macs = []
    for line in text.splitlines():
        line = line.strip().lower()
        if len(line) == 17 and line.count(":") == 5:
            macs.append(line)
    return macs


def stations(ap_iface: str) -> Optional[List[str]]:
    result = _cli(ap_iface, "all_sta")
    return parse_all_sta(result.stdout) if result.ok else None


def deauthenticate(ap_iface: str, mac: str) -> bool:
    return _ok(_cli(ap_iface, "deauthenticate", mac))


def write_acl_files(allowed: List[str], blocked: List[str]) -> None:
    """The MAC lists hostapd reads at start, and again if systemd restarts it after a crash.

    hostapd checks the accept list before the deny list, so a blocked device
    must be off the accept list too. Kept in step with every block and unblock
    made while the hotspot runs, which otherwise live only in the running hostapd.
    """
    fsutil.atomic_write(paths.HOSTAPD_DENY, render_accept(blocked), mode=0o600, label=selinux.HOSTAPD)
    if allowed:
        fsutil.atomic_write(
            paths.HOSTAPD_ACCEPT,
            render_accept([m for m in allowed if m not in blocked]),
            mode=0o600,
            label=selinux.HOSTAPD,
        )


def render_accept(macs: List[str]) -> str:
    return "".join(f"{m}\n" for m in macs)


def deny(ap_iface: str, mac: str) -> bool:
    # hostapd checks the accept list before the deny list, so an allowlisted
    # device must leave the accept list too or the block wouldn't hold.
    _cli(ap_iface, "accept_acl", "DEL_MAC", mac)
    return _ok(_cli(ap_iface, "deny_acl", "ADD_MAC", mac))


def allow(ap_iface: str, mac: str, allowlisted: bool = False) -> bool:
    if allowlisted:
        _cli(ap_iface, "accept_acl", "ADD_MAC", mac)
    return _ok(_cli(ap_iface, "deny_acl", "DEL_MAC", mac))
