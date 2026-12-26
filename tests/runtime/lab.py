"""Helpers for the runtime tests: the lab setup.sh built, its phones and the real twinfi.

Everything here runs real programs as root; nothing is imported by the other tests.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from twinfi_cli.net import iface

HERE = Path(__file__).resolve().parent
LAB_DIR = Path("/run/twinfi-runtime")
ENV_FILE = LAB_DIR / "env"

SYSTEMD = Path("/run/systemd/system").is_dir()  # else services are looked after by another init
INET = "twinfi-inet"  # the fake internet's namespace
SSID = "twinfi-runtime"
PASSWORD = "correct-horse-battery"


class CommandFailed(AssertionError):
    """A command the test relied on failed: its output says why."""


def run(
    argv: Sequence[str],
    *,
    check: bool = True,
    timeout: float = 60,
    input: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv``; with ``check``, a non-zero exit fails the test with its output."""
    proc = subprocess.run(
        list(argv),
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **(env or {})},
        cwd=cwd,
    )
    if check and proc.returncode != 0:
        raise CommandFailed(
            f"{' '.join(argv)} exited with {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def wait_until(predicate: Callable[[], bool], timeout: float, what: str, poll: float = 0.5) -> None:
    """Wait for ``predicate``; fails the test after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {timeout:g}s waiting for {what}")
        time.sleep(poll)


def stays_false(predicate: Callable[[], bool], seconds: float, poll: float = 0.5) -> bool:
    """True if ``predicate`` stays false for ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return False
        time.sleep(poll)
    return not predicate()


def read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


@dataclass(frozen=True)
class Lab:
    ap_if: str  # the hotspot's radio, in the root namespace
    phone_ifs: Sequence[str]
    up_if: str  # the uplink to the fake internet
    up_v4: str  # this computer's address on it: what NAT makes of a device's
    up_v6: str
    server_v4: str  # the fake internet's web server
    server_v6: str
    port: int
    server_name: str  # resolves to the server through this computer's /etc/hosts (dnsmasq)
    home_if: str  # the radio of the Wi-Fi this computer may join, in the fake internet's namespace
    dns_v4: str  # the fake internet's DNS server
    inner_name: str  # a name only that one knows
    channels: int  # how many channels a card can be on at once

    @classmethod
    def load(cls) -> Lab:
        values: Dict[str, str] = {}
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        return cls(
            ap_if=values["AP_IF"],
            phone_ifs=(values["PHONE1_IF"], values["PHONE2_IF"]),
            up_if=values["UP_IF"],
            up_v4=values["UP_V4"],
            up_v6=values["UP_V6"],
            server_v4=values["SERVER_V4"],
            server_v6=values["SERVER_V6"],
            port=int(values["SERVER_PORT"]),
            server_name=values["SERVER_NAME"],
            home_if=values["HOME_IF"],
            dns_v4=values["DNS_V4"],
            inner_name=values["INNER_NAME"],
            channels=int(values["CHANNELS"]),
        )

    def url(self, address: str, path: str = "/ip") -> str:
        host = f"[{address}]" if ":" in address else address
        return f"http://{host}:{self.port}{path}"


def inet(*argv: str, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` in the fake internet."""
    return run(["ip", "netns", "exec", INET, *argv], check=check, timeout=timeout)


@dataclass(frozen=True)
class Lease:
    ip: str
    prefixlen: int
    router: str
    dns: List[str]


def twinfi_binary() -> str:
    """The twinfi under test: next to this Python (a venv), else on PATH, or $TWINFI_RT_BIN."""
    pinned = os.environ.get("TWINFI_RT_BIN")
    if pinned:
        return pinned
    beside = Path(sys.executable).with_name("twinfi")
    if beside.exists():
        return str(beside)
    found = shutil.which("twinfi")
    if found is None:
        raise RuntimeError("twinfi is not installed: pip install -e . (or set TWINFI_RT_BIN)")
    return found


class Phone:
    """A phone: a hwsim radio in a network namespace of its own."""

    def __init__(self, number: int, iface: str) -> None:
        self.ns = f"twinfi-phone{number}"
        self.iface = iface
        self.name = f"phone{number}"
        self.ctrl_dir = LAB_DIR / f"wpa-{self.name}"
        self.conf = LAB_DIR / f"{self.name}-wpa.conf"
        self.pidfile = LAB_DIR / f"{self.name}-wpa.pid"
        self.log = LAB_DIR / f"{self.name}-wpa.log"
        self.lease_file = LAB_DIR / f"{self.name}.lease"
        self._servers: List[subprocess.Popen[bytes]] = []

    def sh(self, *argv: str, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return run(["ip", "netns", "exec", self.ns, *argv], check=check, timeout=timeout)

    @property
    def mac(self) -> str:
        out = run(["ip", "-n", self.ns, "-br", "link", "show", "dev", self.iface]).stdout.split()
        return out[2].lower()

    def background(self, *argv: str) -> None:
        """Run a server on the phone; :meth:`leave` ends it, as every program there."""
        quiet = subprocess.DEVNULL
        self._servers.append(
            subprocess.Popen(["ip", "netns", "exec", self.ns, *argv], stdin=quiet, stdout=quiet, stderr=quiet)
        )

    # ── WiFi ──────────────────────────────────────────────────────────────────

    def start_supplicant(self, ssid: str, password: str, key_mgmt: str = "WPA-PSK") -> None:
        """Start wpa_supplicant and give it one network, as a phone's settings would over its control
        interface. ``key_mgmt`` "SAE" is WPA3 only (with protected frames), "NONE" an open network."""
        self.stop_supplicant()
        self.log.touch()
        to_file = "-f = " in run(["wpa_supplicant", "-h"], check=False).stdout  # Alpine's can't, and prints its help
        self.conf.write_text(f"ctrl_interface=DIR={self.ctrl_dir}\nupdate_config=0\n", encoding="utf-8")
        self.sh(
            "wpa_supplicant",
            "-B",
            "-D",
            "nl80211",
            "-i",
            self.iface,
            "-c",
            str(self.conf),
            "-P",
            str(self.pidfile),
            *(["-f", str(self.log)] if to_file else []),
            "-t",
            "-d",
        )
        wait_until(lambda: self.wpa_status() != {}, 10, f"{self.name}'s wpa_supplicant control socket")
        network = self.wpa_cli("add_network").split()[-1]
        settings = [("ssid", f'"{ssid}"'), ("key_mgmt", key_mgmt), ("scan_ssid", "1")]
        if key_mgmt != "NONE":
            settings += [("psk", f'"{password}"'), ("ieee80211w", "2" if key_mgmt == "SAE" else "1")]
        for key, value in settings:
            if self.wpa_cli("set_network", network, key, value).strip() != "OK":
                raise AssertionError(f"{self.name}'s wpa_supplicant refused {key}={value if key != 'psk' else '…'}")
        self.wpa_cli("enable_network", network)

    def stop_supplicant(self) -> None:
        try:
            pid = int(self.pidfile.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        try:
            os.kill(pid, signal.SIGTERM)
            wait_until(lambda: not Path(f"/proc/{pid}").exists(), 5, "wpa_supplicant to exit", poll=0.1)
        except ProcessLookupError:
            pass  # it had exited already
        self.pidfile.unlink(missing_ok=True)

    def wpa_cli(self, *args: str) -> str:
        result = self.sh("wpa_cli", "-p", str(self.ctrl_dir), "-i", self.iface, *args, check=False, timeout=10)
        return result.stdout if result.returncode == 0 else ""

    def wpa_status(self) -> Dict[str, str]:
        status: Dict[str, str] = {}
        for line in self.wpa_cli("status").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                status[key] = value
        return status

    def connected(self) -> bool:
        return self.wpa_status().get("wpa_state") == "COMPLETED"

    def capability(self, name: str) -> List[str]:
        return self.wpa_cli("get_capability", name).split()

    def join(self, ssid: str = SSID, password: str = PASSWORD, key_mgmt: str = "WPA-PSK", timeout: float = 40) -> None:
        self.start_supplicant(ssid, password, key_mgmt)
        self.wait_connected(timeout)

    def wait_connected(self, timeout: float = 40) -> None:
        try:
            wait_until(self.connected, timeout, f"{self.name} to join the hotspot")
        except AssertionError as exc:
            log = self.log.read_text(encoding="utf-8", errors="replace")
            seen = self.sh("iw", "dev", self.iface, "scan", "dump", check=False).stdout
            told = "\n".join(
                [*log.splitlines()[-25:], "It sees:", *re.findall(r"^BSS \S+|\tSSID: .*|\tfreq: .*", seen, re.M)]
            )
            raise AssertionError(f"{exc}. Its wpa_supplicant said:\n{told}") from None

    def leave(self) -> None:
        """Turn the phone's WiFi off: no supplicant, no DHCP client, no addresses."""
        self.stop_supplicant()
        for pid in run(["ip", "netns", "pids", self.ns], check=False).stdout.split():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass  # it exited meanwhile
        while self._servers:
            self._servers.pop().wait()
        run(["ip", "-n", self.ns, "addr", "flush", "dev", self.iface], check=False)
        run(["ip", "-n", self.ns, "-6", "route", "flush", "dev", self.iface], check=False)
        run(["ip", "-n", self.ns, "link", "set", self.iface, "down"], check=False)
        run(["ip", "-n", self.ns, "link", "set", self.iface, "up"], check=False)
        self.lease_file.unlink(missing_ok=True)
        Path(f"/etc/netns/{self.ns}/resolv.conf").write_text("", encoding="utf-8")

    # ── IP ────────────────────────────────────────────────────────────────────

    def dhcp(self) -> Lease:
        """Ask the hotspot for an IPv4 lease (busybox udhcpc) and configure it as a phone would."""
        self.lease_file.unlink(missing_ok=True)
        run(
            [
                "ip",
                "netns",
                "exec",
                self.ns,
                "busybox",
                "udhcpc",
                "-i",
                self.iface,
                "-f",
                "-q",
                "-n",
                "-t",
                "8",
                "-T",
                "2",
                "-s",
                str(HERE / "udhcpc.sh"),
            ],
            env={"TWINFI_RT_LEASE": str(self.lease_file)},
            timeout=40,
        )
        values: Dict[str, str] = {}
        for line in self.lease_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            values[key] = value.strip()
        prefixlen = ipaddress.IPv4Network(f"0.0.0.0/{values['subnet']}").prefixlen
        lease = Lease(values["ip"], prefixlen, values["router"].split()[0], values["dns"].split())
        run(["ip", "-n", self.ns, "addr", "replace", f"{lease.ip}/{lease.prefixlen}", "dev", self.iface])
        run(["ip", "-n", self.ns, "route", "replace", "default", "via", lease.router, "dev", self.iface])
        Path(f"/etc/netns/{self.ns}/resolv.conf").write_text(
            "".join(f"nameserver {server}\n" for server in lease.dns), encoding="utf-8"
        )
        return lease

    def ipv6_addresses(self) -> List[ipaddress.IPv6Interface]:
        out = run(["ip", "-n", self.ns, "-6", "-o", "addr", "show", "dev", self.iface, "scope", "global"]).stdout
        return [ipaddress.IPv6Interface(cidr) for cidr in re.findall(r"inet6\s+(\S+)", out)]

    def ping(self, address: str, count: int = 3) -> bool:
        return self.sh("ping", "-c", str(count), "-W", "2", address, check=False, timeout=30).returncode == 0

    def lookup(self, server: str, name: str, rrtype: str = "A") -> List[str]:
        """The addresses ``server`` gives for ``name``; none for a name it says isn't there. No answer is an error."""
        result = self.sh("dig", "+short", "+time=2", "+tries=3", f"@{server}", name, rrtype, check=False)
        if result.returncode != 0:
            raise AssertionError(f"{self.name} got no answer from {server}: {result.stdout.strip()}")
        return result.stdout.split()

    def curl(self, url: str, *, max_time: float = 15) -> subprocess.CompletedProcess[str]:
        return self.sh("curl", "-sS", "-g", "--max-time", f"{max_time:g}", url, check=False, timeout=max_time + 10)

    def fetch(self, url: str) -> str:
        """The body of ``url``; fails the test if the phone can't get it."""
        result = self.curl(url)
        if result.returncode != 0:
            raise AssertionError(f"{self.name} could not fetch {url}: {result.stderr.strip()}")
        return result.stdout.strip()

    def fetch_or_none(self, url: str) -> Optional[str]:
        """The body of ``url``; None if the phone can't get it."""
        result = self.curl(url, max_time=4)
        return result.stdout.strip() if result.returncode == 0 else None

    def download_speed(self, url: str, max_time: float = 90) -> float:
        """Bytes per second for a download of ``url``."""
        result = self.sh(
            "curl",
            "-sS",
            "-g",
            "-o",
            "/dev/null",
            "--max-time",
            f"{max_time:g}",
            "-w",
            "%{speed_download}",
            url,
            timeout=max_time + 10,
        )
        return float(result.stdout.strip())


def json_document(text: str) -> object:
    data: object = json.loads(text)
    return data


# ── the computer twinfi runs on ───────────────────────────────────────────────

RUN_DIR = Path("/run/twinfi")
UNITS = (
    "twinfi-hostapd.service",
    "twinfi-dnsmasq.service",
    "twinfi-hostapd-guest.service",
    "twinfi-dnsmasq-guest.service",
    "twinfi-watch.service",
)
# A developer's own settings and history, moved aside while the tests run.
BACKUPS = {
    Path("/etc/twinfi"): Path("/etc/twinfi.runtime-backup"),
    Path("/var/lib/twinfi"): Path("/var/lib/twinfi.runtime-backup"),
}
IPV6_CONF = Path("/proc/sys/net/ipv6/conf")
IP_FORWARD = Path("/proc/sys/net/ipv4/ip_forward")


def keep_own_settings() -> None:
    """Move this computer's own twinfi settings and history aside (:func:`restore_own_settings`)."""
    if run([twinfi_binary(), "status", "--check"], check=False).returncode == 0:
        raise RuntimeError("A hotspot is running: stop it before the runtime tests")
    for path, backup in BACKUPS.items():
        if path.exists() and not backup.exists():
            path.rename(backup)


def restore_own_settings() -> None:
    for path, backup in BACKUPS.items():
        shutil.rmtree(path, ignore_errors=True)
        if backup.exists():
            backup.rename(path)


def ap_interface(lab: Lab) -> str:
    """The virtual interface twinfi's hostapd mode creates on the lab's radio."""
    return f"{lab.ap_if[:12]}_ap"


def _sysctl(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _write(path: Path, value: str) -> None:
    try:
        path.write_text(value + "\n", encoding="utf-8")
    except OSError:
        pass  # the interface is gone


def _per_interface(setting: str) -> Dict[str, str]:
    values = {entry.name: _sysctl(entry / setting) for entry in sorted(IPV6_CONF.iterdir())}
    return {name: value for name, value in values.items() if value is not None}


@dataclass(frozen=True)
class Snapshot:
    """The settings of this computer a hotspot changes, and must put back."""

    ip_forward: Optional[str]
    accept_ra: Dict[str, str]  # per interface ("all" and "default" too)
    forwarding: Dict[str, str]

    @classmethod
    def take(cls) -> Snapshot:
        return cls(_sysctl(IP_FORWARD), _per_interface("accept_ra"), _per_interface("forwarding"))

    def differences(self, now: Snapshot) -> List[str]:
        """What ``now`` has that differs from this snapshot, in words."""
        found = []
        if now.ip_forward != self.ip_forward:
            found.append(f"net.ipv4.ip_forward is {now.ip_forward}, was {self.ip_forward}")
        for kind, before, after in (
            ("accept_ra", self.accept_ra, now.accept_ra),
            ("forwarding", self.forwarding, now.forwarding),
        ):
            found += [
                f"net.ipv6.conf.{name}.{kind} is {after[name]}, was {value}"
                for name, value in before.items()
                if name in after and after[name] != value
            ]
        return found

    def restore(self) -> None:
        for name, value in self.accept_ra.items():
            _write(IPV6_CONF / name / "accept_ra", value)
        for name, value in self.forwarding.items():
            _write(IPV6_CONF / name / "forwarding", value)
        if self.ip_forward is not None:
            _write(IP_FORWARD, self.ip_forward)


def firewall_rules() -> List[str]:
    """twinfi's firewall rules, whichever backend added them."""
    found = []
    for tool in ("iptables-save", "ip6tables-save"):
        if shutil.which(tool):
            found += [f"{tool}: {line}" for line in run([tool]).stdout.splitlines() if "twinfi" in line]
    if shutil.which("nft"):
        found += [f"nft: {line}" for line in run(["nft", "list", "tables"]).stdout.splitlines() if "twinfi" in line]
    return found


def twinfi_processes() -> Dict[int, str]:
    """Programs run for a hotspot (hostapd, dnsmasq), by pid: their command lines name twinfi's run directory."""
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue  # it exited meanwhile
        if f"{RUN_DIR}/" in cmdline:
            found[int(entry.name)] = cmdline
    return found


def active_units() -> List[str]:
    return [unit for unit in UNITS if unit_is("active", unit)]


def unit_is(state: str, unit: str) -> bool:
    """``state``: active or enabled."""
    return SYSTEMD and run(["systemctl", f"is-{state}", "--quiet", unit], check=False).returncode == 0


def _remove_iptables_rules() -> None:
    for tool in ("iptables", "ip6tables"):
        if not shutil.which(tool):
            continue
        table = ""
        for line in run([f"{tool}-save"]).stdout.splitlines():
            if line.startswith("*"):
                table = line[1:]
            elif line.startswith("-A ") and "twinfi" in line:
                run([tool, "-w", "-t", table, "-D", *shlex.split(line)[1:]], check=False)


def scrub(lab: Lab, snapshot: Snapshot) -> None:
    """Remove what a failed test left, so the next one starts clean (its own checks have run)."""
    for unit in UNITS if SYSTEMD else ():
        run(["systemctl", "stop", unit], check=False)
    for pid in twinfi_processes():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # it exited meanwhile
    if shutil.which("nft"):
        for line in run(["nft", "list", "tables"]).stdout.splitlines():
            if "twinfi" in line:  # "table ip twinfi_sites"
                run(["nft", "delete", *line.split()], check=False)
    _remove_iptables_rules()
    for name in (ap_interface(lab), iface.guest_name(ap_interface(lab))):
        run(["iw", "dev", name, "del"], check=False)
    run(["ip", "addr", "flush", "dev", lab.ap_if], check=False)
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    snapshot.restore()
