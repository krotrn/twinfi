"""A tiny simulated Linux network stack for integration tests.

Each fake tool (iw, ip, nmcli, hostapd, ...) is a small executable that calls
``main(<tool>)`` here. They share state through ``world.json`` in
``$TWINFI_FAKE_ROOT`` and mirror interfaces into the fake sysfs that twinfi reads,
so twinfi runs its real code paths — files, daemons, pidfiles — without root or
WiFi hardware.

Starting Python for each command took most of the tests' time, so in the tests
:func:`run_tool` stands in for ``subprocess.run`` and calls the tool directly. The
executables are still what twinfi looks for, and daemons are real processes: shells
that wait (:func:`start_daemon`).
"""

import fcntl
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Literal, NoReturn, Optional, Sequence, Tuple, TypedDict, Union

from twinfi_cli.schema import conforms, problems

TOOLS = (
    "env",
    "iw",
    "ip",
    "nmcli",
    "hostapd",
    "dnsmasq",
    "hostapd_cli",
    "iptables",
    "ip6tables",
    "tc",
    "lspci",
    "lsusb",
    "iptables-restore",
    "ip6tables-restore",
    "iptables-save",
    "ip6tables-save",
)
RESTORE = ("iptables-restore", "ip6tables-restore")


def root() -> Path:
    return Path(os.environ["TWINFI_FAKE_ROOT"])


def sysfs() -> Path:
    return root() / "sys" / "class" / "net"


class ToolFailed(Exception):
    """A tool's error message and exit code."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.message, self.code = message, code


# ── the world ─────────────────────────────────────────────────────────────────


class Link(TypedDict):
    """The WiFi connection of a managed interface."""

    ssid: str
    freq: int


class _Iface(TypedDict):
    type: str  # "managed" or "AP"
    addr: str
    link: Optional[Link]


class Iface(_Iface, total=False):
    ssid: Optional[str]  # an AP's network, once something brought it up
    channel: Optional[str]  # `iw dev X info` channel line


class Station(TypedDict, total=False):
    mac: str  # always set
    tx_bytes: int  # sent to the device
    rx_bytes: int  # received from it
    signal: int  # dBm
    keyid: str  # the key it joined with, if hostapd has a name for it
    guest: bool  # on the guest network's interface


class NmConnection(TypedDict):
    iface: str
    ssid: str
    active: bool


class SavedVpn(TypedDict):
    name: str  # its interface's too
    file: str
    keyfile: str
    active: bool


class _World(TypedDict):
    phy_info: str  # `iw phy` output
    ifaces: Dict[str, Iface]
    addrs: List[str]
    nm: Dict[str, NmConnection]
    iptables: List[str]
    stations: List[Station]
    hostapd_fails: bool
    reg: str


class World(_World, total=False):
    hostapd_conf: str  # the last config hostapd was started with
    guest_hostapd_fails: bool  # the driver doesn't start a second network
    hostapd_rejects: List[str]  # options hostapd refuses to start with
    hostapd_never_enables: bool
    denied: List[str]  # hostapd_cli deny_acl
    hostapd_keeps_config: bool  # told to read its config again, it doesn't take it
    accepted: List[str]
    tc: List[str]  # tc commands
    clsact: List[str]  # the interfaces with a clsact qdisc
    metered: str  # what `nmcli -g METERED general` prints
    nm_version: str  # what `nmcli --version` reports
    offline: bool  # no IPv4 default route
    ipv6_uplink: bool  # the computer's own connection has IPv6 (a default route)
    ip6tables: List[str]  # rules, as iptables has them
    vpns: List[str]  # WireGuard interfaces that are up
    saved: Dict[str, SavedVpn]  # NetworkManager's connections made from a VPN's file, by UUID
    vpn_fails: str  # what NetworkManager says when it is to connect one
    nm_wifi_only: bool  # it manages nothing else, as on Ubuntu Server
    no_openvpn: bool  # its OpenVPN plugin isn't installed
    nm_refuses: bool  # it doesn't take a VPN's keyfile
    policy: List[str]  # what `ip rule` and `ip route ... table` were given, as `ip` shows it
    addrs6: List[str]  # IPv6 addresses twinfi added
    in_range: List[Link]  # the networks a scan finds
    scan_fails: bool  # the driver doesn't scan while a hotspot runs
    known: Dict[str, str]  # the Wi-Fi networks NetworkManager saved: name by UUID
    wifi_reason: str  # why NetworkManager's Wi-Fi is off, as `nmcli -g GENERAL.REASON` says it
    calls: List[List[str]]  # every tool run, as argv; only in what load() returns (CALLS)


# A tool's output, or ("daemon", pidfile) for one that forks into the background.
Output = Union[str, Tuple[str, str]]


# ── setup helpers (used by tests) ─────────────────────────────────────────────


def create(root: Path, phy_info: str, link: Optional[Link] = None, **extra: object) -> None:
    world: Dict[str, object] = {
        "phy_info": phy_info,
        "ifaces": {"wlo1": {"type": "managed", "addr": "e4:00:00:00:00:01", "link": link}},
        "addrs": ["192.168.1.23/24"],
        "nm": {},
        "iptables": [],
        "stations": [],
        "hostapd_fails": False,
        "reg": "IN",
    }
    world.update(extra)
    (root / "world.json").write_text(json.dumps(world))
    sysfs = root / "sys" / "class" / "net" / "wlo1"
    (sysfs / "phy80211").mkdir(parents=True)
    (sysfs / "phy80211" / "name").write_text("phy0\n")
    (sysfs / "device").mkdir()
    (sysfs / "operstate").write_text("up\n")


def install_tools(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    here = Path(__file__).resolve().parent
    for tool in TOOLS:
        exe = bindir / tool
        exe.write_text(
            f"#!{sys.executable}\nimport sys\nsys.path[:0] = [{str(here)!r}, {str(here.parents[1])!r}]\n"
            f"import fakeworld\nfakeworld.main({tool!r})\n"
        )
        exe.chmod(0o755)


def _checked(data: object) -> World:
    if not conforms(data, World):
        raise ValueError(f"world.json: {'; '.join(problems(data, World))}")
    return data


# The log of tool runs, a line each. Apart from the world, which every tool reads and writes
# whole: a log in it made a test slower with each command.
CALLS = "calls.jsonl"


def load(root: Path) -> World:
    data = _checked(json.loads((root / "world.json").read_text()))
    log = root / CALLS
    data["calls"] = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return data


def save(root: Path, data: World) -> None:
    """Put a changed world from :func:`load` in place."""
    (root / "world.json").write_text(json.dumps({key: value for key, value in data.items() if key != "calls"}))


# ── shared state ──────────────────────────────────────────────────────────────


@contextmanager
def world() -> Iterator[World]:
    with open(root() / "world.json", "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        data = _checked(json.load(f))
        yield data
        f.seek(0)
        f.truncate()
        json.dump(data, f)


def add_iface(w: World, name: str, iftype: str) -> None:
    w["ifaces"][name] = {"type": iftype, "addr": "02:00:00:00:00:99", "link": None}
    (sysfs() / name).mkdir(parents=True, exist_ok=True)
    (sysfs() / name / "operstate").write_text("up\n")


def del_iface(w: World, name: str) -> None:
    w["ifaces"].pop(name, None)
    for child in (sysfs() / name).glob("*"):
        child.unlink()
    if (sysfs() / name).exists():
        (sysfs() / name).rmdir()


def fail(msg: str, code: int = 1) -> NoReturn:
    raise ToolFailed(msg, code)


def setting(name: str, text: str) -> str:
    """``name=value`` from a config file, as a tool would read it."""
    match = re.search(rf"^{re.escape(name)}=(.+)$", text, re.M)
    if match is None:
        fail(f"no {name}= in the configuration")
    return match.group(1)


def daemonize(pidfile: str, on_start: Callable[[], None]) -> NoReturn:
    """Fork like a real -B daemon: parent writes the pidfile and exits."""
    pid = os.fork()
    if pid:
        Path(pidfile).write_text(f"{pid}\n")
        sys.exit(0)
    os.setsid()
    on_start()
    for fd in (0, 1, 2):
        os.close(fd)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # hostapd reads its config again; the tests read the file
    time.sleep(120)
    sys.exit(0)


# ── tools ─────────────────────────────────────────────────────────────────────


def iw(w: World, a: List[str]) -> Output:
    if a == ["dev"]:
        out = ["phy#0"]
        for name, i in w["ifaces"].items():
            out += [f"\tInterface {name}", f"\t\taddr {i['addr']}", f"\t\ttype {i['type']}"]
            if i.get("ssid"):
                out.append(f"\t\tssid {i['ssid']}")
        return "\n".join(out)
    if a[:1] == ["phy"] or a == ["list"]:
        return w["phy_info"]
    if a == ["reg", "get"]:
        return f"global\ncountry {w['reg']}: DFS-ETSI\n"
    if a[0] == "dev":
        return _iw_dev(w, a[1], a[2:])
    fail(f"fake iw: unsupported {a}")


def _is_guest(name: str) -> bool:
    return name.endswith("_gu")


def _stations(w: World, name: str) -> List[Station]:
    return [s for s in w["stations"] if s.get("guest", False) == _is_guest(name)]


def _iw_station(w: World, name: str, cmd: List[str]) -> str:
    if cmd == ["dump"]:
        return "\n".join(_station_dump(s, name) for s in _stations(w, name))
    if cmd[:1] == ["del"]:
        w["stations"] = [s for s in w["stations"] if s["mac"] != cmd[1]]
        return ""
    fail(f"fake iw: unsupported station {cmd}")


def _iw_scan(w: World, name: str) -> str:
    if w.get("scan_fails"):
        fail("command failed: Operation not supported (-95)", 161)
    return "".join(
        f"BSS aa:bb:cc:dd:ee:{n:02x}(on {name})\n\tfreq: {seen['freq']}.0\n\tsignal: -{50 + n}.00 dBm\n\tSSID: {seen['ssid']}\n"
        for n, seen in enumerate(w.get("in_range", []))
    )


def _iw_dev(w: World, name: str, cmd: List[str]) -> Output:
    """``iw dev NAME ...``."""
    iface = w["ifaces"].get(name)
    if iface is None:
        fail("command failed: No such device (-19)", 237)
    if cmd == ["info"]:
        ssid = f"\tssid {iface['ssid']}\n" if iface.get("ssid") else ""
        channel = f"\t{iface['channel']}\n" if iface.get("channel") else ""
        return f"Interface {name}\n{ssid}\ttype {iface['type']}\n{channel}"
    if cmd == ["link"]:
        link = iface.get("link")
        if not link or iface["type"] != "managed":
            return "Not connected."
        signal = "\tsignal: -75 dBm\n"
        return f"Connected to aa:bb:cc:dd:ee:ff (on {name})\n\tSSID: {link['ssid']}\n\tfreq: {link['freq']}.0\n{signal}"
    if cmd[:1] == ["scan"]:
        return _iw_scan(w, name)
    if cmd[:2] == ["interface", "add"]:
        # Like real drivers: "type AP" right away, but no SSID until something
        # actually brings the AP up.
        add_iface(w, cmd[2], "AP" if cmd[-1] == "__ap" else "managed")
        return ""
    if cmd == ["del"]:
        del_iface(w, name)
        w["addrs"] = w["addrs"][: 2 if _is_guest(name) else 1]  # its address goes with it; the WiFi's stays
        return ""
    if cmd[:1] == ["station"]:
        return _iw_station(w, name, cmd[1:])
    fail(f"fake iw: unsupported dev {name} {cmd}")


def ip(w: World, a: List[str]) -> Output:
    if a[:2] == ["-d", "-j"] or a[1:2] == ["rule"] or "table" in a[2:] and a[0] == "-4" or a[-1] in w.get("vpns", []):
        return _vpn_ip(w, a)
    if a[:4] == ["-4", "-o", "addr", "show"]:
        return "\n".join(f"3: x    inet {cidr} brd 0" for cidr in w["addrs"])
    if a[:3] == ["-4", "route", "show"]:
        if w.get("offline"):
            return ""
        return "default via 192.168.1.1 dev wlo1\n192.168.1.0/24 dev wlo1 proto kernel"
    if a[:3] == ["-4", "route", "get"]:
        return f"{a[3]} via 192.168.1.1 dev wlo1 src 192.168.1.23"
    if a[:3] == ["-4", "neigh", "show"]:
        return ""
    if a[:2] == ["addr", "add"]:
        w["addrs"].append(a[2])
        return ""
    if a[:3] == ["-4", "addr", "flush"] or a[:2] == ["link", "set"]:
        return ""
    if a[:1] == ["-6"]:
        return _ip6(w, a[1:])
    fail(f"fake ip: unsupported {a}")


def _vpn_ip(w: World, a: List[str]) -> Output:
    """What twinfi asks and sets for a VPN."""
    if a == ["-d", "-j", "link", "show"]:
        plain = [{"ifname": name, "mtu": 1500, "flags": ["UP"]} for name in w["ifaces"]]
        flags, info = ["POINTOPOINT", "NOARP", "UP"], {"info_kind": "wireguard"}
        vpns = [{"ifname": name, "mtu": 1420, "flags": flags, "linkinfo": info} for name in w.get("vpns", [])]
        return json.dumps([*plain, *vpns])
    if a[-1] in w.get("vpns", []) and "addr" in a:
        return f"9: {a[-1]}    inet 10.8.0.2/32 scope global {a[-1]}"
    return _policy(w, a[1:])


def _policy(w: World, a: List[str]) -> Output:
    """``ip -4 rule`` and ``ip -4 route ... table``."""
    shown = w.setdefault("policy", [])
    if a == ["rule", "show"]:
        return "\n".join(line for line in shown if "lookup" in line)
    if a[:2] == ["rule", "add"]:
        shown.append(f"{a[3]}:\tfrom all {' '.join(a[4:])}")
    elif a[:2] == ["rule", "del"]:
        w["policy"] = [line for line in shown if not line.startswith(f"{a[3]}:")]
    elif a[:2] == ["route", "show"]:
        return "\n".join(line for line in shown if "lookup" not in line)
    elif a[:2] == ["route", "replace"]:
        line = " ".join(a[2 : a.index("table")])
        w["policy"] = [each for each in shown if _route_key(each) != _route_key(line)] + [line]
    elif a[:2] == ["route", "del"]:
        w["policy"] = [line for line in shown if not line.startswith("default ")]
    elif a[:2] == ["route", "flush"]:
        w["policy"] = [line for line in shown if "lookup" in line]
    return ""


def _route_key(line: str) -> Tuple[str, str]:
    """What tells a route from others, as the kernel sees it: where to, and the metric."""
    return line.replace("unreachable ", "").split()[0], line.partition(" metric ")[2]


def _ip6(w: World, a: List[str]) -> Output:
    if a[:2] == ["addr", "flush"]:
        return ""
    if a[:2] == ["route", "get"]:
        if not w.get("ipv6_uplink"):
            fail("RTNETLINK answers: Network is unreachable", 2)
        return f"{a[2]} from :: via fe80::1 dev wlo1 proto ra src 2001:db8:1::5 metric 600\n"
    if a[:3] in (["-o", "addr", "show"], ["route", "show", "table"]):
        return ""
    if a[:2] == ["addr", "replace"]:
        if a[2] not in w.setdefault("addrs6", []):
            w["addrs6"].append(a[2])
        return ""
    if a[:2] == ["addr", "del"]:
        w.setdefault("addrs6", []).remove(a[2])
        return ""
    fail(f"fake ip -6: unsupported {a}")


NM_SCANS = {
    "FREQ,SIGNAL": "2412 MHz:80\n2437 MHz:30\n2462 MHz:75\n",
    "IN-USE,FREQ,SIGNAL,SSID": "*:2437 MHz:80:HomeNet\n :5180 MHz:60:HomeNet\n",
}


def nmcli(w: World, a: List[str]) -> Output:
    said = _nm_saved_wifi(w, a)
    said = said if said is not None else _nm_vpn(w, a)
    return said if said is not None else _nm_other(w, a)


def _nm_saved_wifi(w: World, a: List[str]) -> Optional[str]:
    """``nmcli`` about the computer's own Wi-Fi connections; None if it is about something else."""
    if a[:2] == ["-g", "GENERAL.STATE,GENERAL.REASON,GENERAL.AUTOCONNECT"]:
        return f"30 (disconnected)\n{w.get('wifi_reason', '53 (The Wi-Fi network could not be found)')}\nyes"
    if a == ["-t", "-f", "UUID,TYPE", "connection", "show"]:
        return "".join(f"{uuid}:802-11-wireless\n" for uuid in w.get("known", {}))
    if a[:4] == ["-e", "no", "-t", "-f"]:
        return "".join(
            f"connection.uuid:{uuid}\nconnection.autoconnect:yes\nconnection.interface-name:\n802-11-wireless.ssid:{name}\n"
            "802-11-wireless.mode:infrastructure\n\n"
            for uuid, name in w.get("known", {}).items()
        )
    if a[:5] == ["--wait", "0", "connection", "up", "uuid"] and a[5] in w.get("known", {}):
        return ""  # it tries; a test says whether the Wi-Fi comes back
    if a == ["--wait", "0", "device", "connect", "wlo1"]:
        return ""
    return None


def _nm_other(w: World, a: List[str]) -> Output:
    if a[:2] == ["device", "set"]:
        return ""
    if a[:1] == ["connection"]:
        return _nm_connection(w, a[1:])
    if a[:3] == ["general", "reload", "conf"]:
        return ""
    if a[:2] == ["-g", "GENERAL.STATE"]:
        known = a[-1] in w["ifaces"] or any(vpn["name"] == a[-1] for vpn in w.get("saved", {}).values())
        return "30 (disconnected)" if known else ""
    if a[:1] == ["--wait"]:
        con = w["nm"].get(a[-1])
        if con is None:
            fail("Error: unknown connection", 10)
        con["active"] = True
        w["ifaces"][con["iface"]].update({"type": "AP", "ssid": con["ssid"]})
        (root() / "ip_forward").write_text("1\n")  # to share the connection; it never turns that off
        return "Connection successfully activated"
    if a == ["--version"]:
        return f"nmcli tool, version {w.get('nm_version', '1.46.0')}"
    if a == ["-g", "METERED", "general"]:
        return w.get("metered", "unknown")
    if a[:2] == ["-t", "-f"] and a[2] in NM_SCANS:
        return NM_SCANS[a[2]]
    fail(f"fake nmcli: unsupported {a}")


def _nm_vpn(w: World, a: List[str]) -> Optional[str]:
    """``nmcli`` about the connections of VPNs, which twinfi names by their UUID; None if it is about another."""
    saved = w.setdefault("saved", {})
    if a[:3] == ["connection", "import", "--temporary"]:
        return _nm_import(w, Path(a[-1]))
    if a[:2] == ["connection", "load"] and not a[2].endswith("twinfi-hotspot.nmconnection"):
        text = Path(a[2]).read_text()
        if not w.get("nm_refuses"):
            name = setting("id", text)
            saved[setting("uuid", text)] = {"name": name, "file": a[2], "keyfile": text, "active": False}
        return ""
    if a == ["-e", "no", "-g", "UUID,FILENAME", "connection", "show"]:
        return "\n".join(f"{uuid}:{each['file']}" for uuid, each in saved.items())
    if a == ["-g", "UUID", "connection", "show", "--active"]:
        return "\n".join(uuid for uuid, each in saved.items() if each["active"])
    if a == ["-t", "-f", "RUNNING", "general"]:
        return "running"
    return _nm_one(w, saved, a) if a[-2:-1] == ["uuid"] else None


def _nm_one(w: World, saved: Dict[str, SavedVpn], a: List[str]) -> str:
    """Connect, disconnect, delete or show the one whose UUID comes last."""
    vpn = saved.get(a[-1])
    if vpn is None:
        fail(f"Error: unknown connection '{a[-1]}'.", 10)
    if "GENERAL.STATE" in a:
        return "activated" if vpn["active"] else ""
    if "up" in a:
        if vpn["active"]:
            fail(f"Error: Connection activation failed: Connection '{vpn['name']}' is already active", 4)
        # Of a key that is there twice in one file NetworkManager takes the last.
        confs = (root() / "run" / "NetworkManager-conf.d").glob("*.conf")
        lists = [conf.read_text().rpartition("\nunmanaged-devices+=")[2].splitlines()[0].split(";") for conf in confs]
        if any(all(device.startswith("except:") for device in each) for each in lists):
            fail("With nothing but exceptions, NetworkManager manages no other device any more")
        managed = "type=vpn" in vpn["keyfile"] or any(f"except:interface-name:{vpn['name']}" in each for each in lists)
        if w.get("nm_wifi_only") and not managed:
            fail("Error: Connection activation failed: Activation failed because the device is unmanaged", 4)
        if w.get("vpn_fails"):
            fail(f"Error: Connection activation failed: {w['vpn_fails']}\nHint: use 'journalctl'", 4)
        _nm_switch(w, vpn, True)
    elif "down" in a or "delete" in a:
        _nm_switch(w, vpn, False)
        if "delete" in a:
            Path(saved.pop(a[-1])["file"]).unlink(missing_ok=True)
    return a[-1]


def _nm_switch(w: World, vpn: SavedVpn, on: bool) -> None:
    vpn["active"] = on
    w["vpns"] = [name for name in w.get("vpns", []) if name != vpn["name"]] + ([vpn["name"]] if on else [])
    statistics = sysfs() / vpn["name"] / "statistics"
    if on:
        statistics.mkdir(parents=True, exist_ok=True)
        (statistics / "rx_bytes").write_text("92\n")
    elif statistics.exists():
        shutil.rmtree(statistics.parent)


def _nm_import(w: World, config: Path) -> str:
    """What the plugin makes of an OpenVPN file, cut to what the tests look at."""
    if w.get("no_openvpn"):
        fail('Error: failed to load VPN plugin: unknown VPN plugin "org.freedesktop.NetworkManager.openvpn".', 1)
    text = config.read_text()
    if "cipher WRONG" in text:
        fail(f"Error: failed to import '{config}': configuration error: unsupported cipher (line 3).", 1)
    uuid = "0a3517b8-7dd6-4a9d-be00-381bca6063dd"
    data = [f"{line.split()[0]}={line.split()[1]}" for line in text.splitlines() if len(line.split()) > 1]
    made = config.parent / "made.nmconnection"
    made.write_text(
        f"[connection]\nid={config.stem}\nuuid={uuid}\ntype=vpn\n\n[vpn]\n"
        + "\n".join([*data, "password-flags=1", "service-type=org.freedesktop.NetworkManager.openvpn"])
        + "\n\n[ipv4]\nmethod=auto\n"
    )
    w.setdefault("saved", {})[uuid] = {
        "name": config.stem,
        "file": str(made),
        "keyfile": made.read_text(),
        "active": False,
    }
    return f"Connection '{config.stem}' ({uuid}) successfully added."


def _nm_connection(w: World, a: List[str]) -> Output:
    """``nmcli connection ...``."""
    if a[:1] == ["load"]:
        text = Path(a[1]).read_text()
        con_id = setting("id", text)
        ssid = bytes(int(b) for b in setting("ssid", text).strip(";").split(";")).decode()
        iface = setting("interface-name", text)
        w["nm"][con_id] = {"iface": iface, "ssid": ssid, "active": False}
        return ""
    if a[:1] == ["down"]:
        con = w["nm"].get(a[-1])
        if not con or not con["active"]:
            fail("Error: not active", 10)
        con["active"] = False
        if con["iface"] in w["ifaces"]:
            w["ifaces"][con["iface"]].update({"type": "managed", "ssid": None})
        return ""
    if a[:1] == ["delete"]:
        w["nm"].pop(a[-1], None)
        return ""
    fail(f"fake nmcli: unsupported connection {a}")


def hostapd(w: World, a: List[str]) -> Output:
    if a == ["-v"]:
        fail("hostapd v2.11", 1)  # as it does
    if w["hostapd_fails"]:
        fail("nl80211: Could not configure driver mode", 1)
    conf = Path(a[-1]).read_text()
    if any(option in conf for option in w.get("hostapd_rejects", [])):
        fail("Line 12: unknown configuration item", 1)
    iface = setting("interface", conf)
    if _is_guest(iface) and w.get("guest_hostapd_fails"):
        fail("nl80211: Could not set up a second network", 1)
    if not _is_guest(iface):
        w["hostapd_conf"] = conf
    if not w.get("hostapd_never_enables"):  # e.g. NetworkManager holding the interface
        w["ifaces"][iface]["ssid"] = bytes.fromhex(setting("ssid2", conf)).decode()
    return ("daemon", a[a.index("-P") + 1])


def dnsmasq(w: World, a: List[str]) -> Output:
    if a == ["--version"]:
        return "Dnsmasq version 2.91  Copyright (c) 2000-2025 Simon Kelley"
    pidfile = next(x.split("=", 1)[1] for x in a if x.startswith("--pid-file="))
    conf = Path(next(x.split("=", 1)[1] for x in a if x.startswith("--conf-file="))).read_text()
    listening = root() / "proc-net" / "udp"
    listening.parent.mkdir(exist_ok=True)
    rows = [f"0: 00000000:{int(line[5:]):04X} 0:0 07\n" for line in conf.splitlines() if line.startswith("port=")]
    before = listening.read_text().splitlines(True)[1:] if listening.exists() else []
    listening.write_text("".join(["head\n", *dict.fromkeys(before + rows)]))
    return ("daemon", pidfile)


def hostapd_cli(w: World, a: List[str]) -> Output:
    iface = a[a.index("-i") + 1]
    cmd = a[a.index("-i") + 2 :]
    if cmd == ["status"]:
        entry = w["ifaces"].get(iface)
        enabled = entry.get("ssid") if entry else None
        return f"state={'ENABLED' if enabled else 'DISABLED'}\nphy=phy0"
    if cmd == ["all_sta"]:
        here = _stations(w, iface)
        keys = (f"\nkeyid={s['keyid']}" if "keyid" in s else "" for s in here)
        return "\n".join(f"{s['mac']}\nflags=[AUTH][ASSOC]{key}" for s, key in zip(here, keys, strict=True))
    if cmd == ["reload_wpa_psk"]:
        keys_left = (root() / "run" / "hostapd.psks").read_text()
        w["stations"] = [s for s in w["stations"] if "keyid" not in s or f"keyid={s['keyid']} " in keys_left]
        return "OK"
    if cmd[0] == "deauthenticate":
        w["stations"] = [s for s in w["stations"] if s["mac"] != cmd[1]]
        return "OK"
    if cmd[0] in ("deny_acl", "accept_acl"):
        acl = w.setdefault("denied", []) if cmd[0] == "deny_acl" else w.setdefault("accepted", [])
        if cmd[1] == "SHOW":  # what hostapd read, unless it kept its old settings
            return "" if w.get("hostapd_keeps_config") else (root() / "run" / "hostapd.deny").read_text()
        if cmd[1] == "ADD_MAC" and cmd[2] not in acl:
            acl.append(cmd[2])
        elif cmd[1] == "DEL_MAC" and cmd[2] in acl:
            acl.remove(cmd[2])
        return "OK"
    fail(f"fake hostapd_cli: unsupported {a}")


def _station_dump(station: Station, iface: str) -> str:
    """One device in `iw dev <iface> station dump`: only the fields the world sets."""
    lines = [f"Station {station['mac']} (on {iface})"]
    if "tx_bytes" in station:
        lines.append(f"\ttx bytes:\t{station['tx_bytes']}")
    if "rx_bytes" in station:
        lines.append(f"\trx bytes:\t{station['rx_bytes']}")
    if "signal" in station:
        lines.append(f"\tsignal:  \t{station['signal']} [{station['signal'] - 2}] dBm")
    return "\n".join(lines)


def iptables(w: World, a: List[str]) -> Output:
    if a == ["--version"]:
        return "iptables v1.8.11 (nf_tables)"
    return _rules(w["iptables"], a)


def iptables_restore(w: World, tool: str, stdin: str) -> Output:
    family: Literal["iptables", "ip6tables"] = "ip6tables" if tool.startswith("ip6") else "iptables"
    rules, table = list(w.setdefault(family, [])), ""
    for line in stdin.splitlines():
        if line.startswith("*"):
            table = line[1:]
        elif line.startswith(":"):
            _rules(rules, ["-w", "-t", table, "-F", line[1:].split()[0]])
        elif line != "COMMIT":
            _rules(rules, ["-w", "-t", table, *line.split()])
    w[family] = rules
    return ""


def _saved(rules: List[str], a: List[str]) -> Output:
    """``iptables-save -t TABLE``"""
    return "\n".join(f"-A {rule[len(a[1]) + 1 :]}" for rule in rules if rule.startswith(f"{a[1]} "))


def ip6tables(w: World, a: List[str]) -> Output:
    return _rules(w.setdefault("ip6tables", []), a)


def _rules(rules: List[str], a: List[str]) -> Output:
    table, op, chain = a[a.index("-t") + 1], a[3], a[4]
    rule = " ".join([table, chain, *a[6 if op == "-I" else 5 :]])
    if op == "-I":
        rules.append(rule)
        return ""
    if op == "-A":
        rules.append(rule)
        return ""
    if op in ("-F", "-X"):
        rules[:] = [each for each in rules if not each.startswith(f"{table} {chain} ")]
        return ""
    if rule in rules:
        if op != "-C":
            rules.remove(rule)
        return ""
    fail("iptables: Bad rule (does a matching rule exist in that chain?).", 1)


def tc(w: World, a: List[str]) -> Output:
    w.setdefault("tc", []).append(" ".join(a))
    if a[0] != "qdisc":
        return ""
    attached, dev = w.setdefault("clsact", []), a[a.index("dev") + 1]
    if a[1] == "show":
        return "qdisc clsact ffff: parent ffff:fff1" if dev in attached else ""
    if a[1] == "del":
        attached.remove(dev)
    elif dev in attached:
        fail("Error: Exclusivity flag on, cannot modify.", 2)
    else:
        attached.append(dev)
    return ""


def silent(w: World, a: List[str]) -> Output:
    return ""


TOOL_HANDLERS: Dict[str, Callable[[World, List[str]], Output]] = {
    "env": lambda w, a: TOOL_HANDLERS[a[1]](w, a[2:]),  # env NAME=VALUE tool ...
    "iw": iw,
    "ip": ip,
    "nmcli": nmcli,
    "hostapd": hostapd,
    "dnsmasq": dnsmasq,
    "hostapd_cli": hostapd_cli,
    "iptables": iptables,
    "ip6tables": ip6tables,
    "iptables-save": lambda w, a: _saved(w["iptables"], a),
    "ip6tables-save": lambda w, a: _saved(w.get("ip6tables", []), a),
    "tc": tc,
    "lspci": silent,
    "lsusb": silent,
}


def call(tool: str, args: List[str], stdin: str) -> Output:
    with world() as w:
        with open(root() / CALLS, "a") as log:
            log.write(json.dumps([tool, *args]) + "\n")
        return iptables_restore(w, tool, stdin) if tool in RESTORE else TOOL_HANDLERS[tool](w, args)


def main(tool: str) -> None:
    try:
        result = call(tool, sys.argv[1:], sys.stdin.read() if tool in RESTORE else "")
    except ToolFailed as exc:
        print(exc.message, file=sys.stderr)
        sys.exit(exc.code)
    if isinstance(result, tuple):
        daemonize(result[1], lambda: None)
    if result:
        print(result)


# The daemons run_tool started, for stop_daemons.
_daemons: List["subprocess.Popen[bytes]"] = []


def start_daemon(tool: str, pidfile: str) -> None:
    """A process twinfi takes for ``tool`` (it looks at the command line), until it is stopped."""
    script = root() / "daemons" / tool
    script.parent.mkdir(exist_ok=True)
    if not script.exists():  # else the one before may be reading it, and would find it empty
        # A SIGHUP has hostapd read its config again; here the tests read the file.
        script.write_text("trap '' HUP\necho ready\nread _\n")
    process = subprocess.Popen(
        ["/bin/sh", str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _daemons.append(process)
    assert process.stdout is not None
    process.stdout.readline()  # before that, a SIGHUP would end it
    Path(pidfile).write_text(f"{process.pid}\n")


def stop_daemons() -> None:
    """End every daemon a test started, also those it lost sight of."""
    while _daemons:
        with _daemons.pop() as process:
            process.kill()


def run_tool(
    argv: Sequence[str], *, input: Optional[str] = None, capture_output: bool = False, **options: object
) -> "subprocess.CompletedProcess[str]":
    """``subprocess.run`` for twinfi_cli.core.shell, without a process of its own for a fake tool."""
    exe, errors = Path(argv[0]), options.get("stderr")
    daemonizes = isinstance(errors, io.IOBase)  # its output goes to files
    if exe.parent != root() / "bin" or not (capture_output or daemonizes):
        return _run(argv, input=input, capture_output=capture_output, **options)  # type: ignore[call-overload,no-any-return]
    try:
        result = call(exe.name, list(argv[1:]), input or "")
    except ToolFailed as exc:
        if isinstance(errors, io.TextIOBase):
            errors.write(f"{exc.message}\n")
        return subprocess.CompletedProcess(argv, exc.code, "", f"{exc.message}\n")
    if isinstance(result, tuple):
        assert daemonizes, f"{exe.name} would wait for its daemon: shell.run needs daemonizes=True"
        start_daemon(exe.name, result[1])
        result = ""
    return subprocess.CompletedProcess(argv, 0, f"{result}\n" if result else "", "")


_run = subprocess.run
