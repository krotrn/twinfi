"""Helpers for the runtime tests: the lab setup.sh built, its phones and the real twinfi.

Everything here runs real programs as root; nothing is imported by the other tests.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence

HERE = Path(__file__).resolve().parent
LAB_DIR = Path("/run/twinfi-runtime")
ENV_FILE = LAB_DIR / "env"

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
) -> subprocess.CompletedProcess[str]:
    """Run ``argv``; with ``check``, a non-zero exit fails the test with its output."""
    proc = subprocess.run(
        list(argv),
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **(env or {})},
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
        )

    def url(self, address: str, path: str = "/ip") -> str:
        host = f"[{address}]" if ":" in address else address
        return f"http://{host}:{self.port}{path}"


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

    def sh(self, *argv: str, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return run(["ip", "netns", "exec", self.ns, *argv], check=check, timeout=timeout)

    @property
    def mac(self) -> str:
        out = run(["ip", "-n", self.ns, "-br", "link", "show", "dev", self.iface]).stdout.split()
        return out[2].lower()

    # ── WiFi ──────────────────────────────────────────────────────────────────

    def start_supplicant(self, ssid: str, password: str, key_mgmt: str = "WPA-PSK") -> None:
        """Start wpa_supplicant for one network; ``key_mgmt`` "SAE" is WPA3 only (with protected frames)."""
        self.stop_supplicant()
        pmf = 2 if key_mgmt == "SAE" else 1
        self.conf.write_text(
            f"ctrl_interface=DIR={self.ctrl_dir}\n"
            "update_config=0\n"
            "network={\n"
            f'    ssid="{ssid}"\n'
            f'    psk="{password}"\n'
            f"    key_mgmt={key_mgmt}\n"
            f"    ieee80211w={pmf}\n"
            "    scan_ssid=1\n"
            "}\n",
            encoding="utf-8",
        )
        self.conf.chmod(0o600)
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
            "-f",
            str(self.log),
            "-t",
            "-d",
        )
        wait_until(lambda: self.wpa_status() != {}, 10, f"{self.name}'s wpa_supplicant control socket")

    def stop_supplicant(self) -> None:
        try:
            pid = int(self.pidfile.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        try:
            os.kill(pid, signal.SIGTERM)
            wait_until(lambda: not Path(f"/proc/{pid}").exists(), 5, "wpa_supplicant to exit", poll=0.1)
        except ProcessLookupError:
            pass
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
        wait_until(self.connected, timeout, f"{self.name} to join the hotspot")

    def leave(self) -> None:
        """Turn the phone's WiFi off: no supplicant, no DHCP client, no addresses."""
        self.stop_supplicant()
        for pid in run(["ip", "netns", "pids", self.ns], check=False).stdout.split():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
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
        out = self.sh("dig", "+short", "+time=2", "+tries=3", f"@{server}", name, rrtype, check=False).stdout
        return out.split()

    def curl(self, url: str, *, max_time: float = 15) -> subprocess.CompletedProcess[str]:
        return self.sh("curl", "-sS", "-g", "--max-time", f"{max_time:g}", url, check=False, timeout=max_time + 10)

    def fetch(self, url: str) -> str:
        """The body of ``url``; fails the test if the phone can't get it."""
        result = self.curl(url)
        if result.returncode != 0:
            raise AssertionError(f"{self.name} could not fetch {url}: {result.stderr.strip()}")
        return result.stdout.strip()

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
