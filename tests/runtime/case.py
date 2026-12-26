"""What the runtime tests share: twinfi on the lab's radio, its phones off, and the computer clean again after."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence, cast

from tests.runtime.lab import (
    ENV_FILE,
    PASSWORD,
    RUN_DIR,
    SSID,
    Lab,
    Lease,
    Phone,
    Snapshot,
    active_units,
    ap_interface,
    firewall_rules,
    json_document,
    keep_own_settings,
    restore_own_settings,
    run,
    scrub,
    twinfi_binary,
    twinfi_processes,
    unit_is,
)
from twinfi_cli.schema import ClientJson, HotspotJson, StartJson, Status

RUNTIME = os.environ.get("TWINFI_RUNTIME") == "1"
SKIP_REASON = "runtime tests: set TWINFI_RUNTIME=1 and run as root in the lab of tests/runtime/setup.sh"


def set_up() -> None:
    """For a module's ``setUpModule``: a lab is there, and this computer's own settings are out of the way."""
    if not RUNTIME:
        return
    # Asked for, so a lab that isn't there is an error, not a skip.
    if os.geteuid() != 0:
        raise RuntimeError("TWINFI_RUNTIME=1: the runtime tests need root")
    if not ENV_FILE.exists():
        raise RuntimeError(f"TWINFI_RUNTIME=1 but {ENV_FILE} is missing: run tests/runtime/setup.sh first")
    for unit in ("twinfi.service", "twinfi-on.timer"):  # they start a hotspot meanwhile, and the tests turn them off
        if unit_is("enabled", unit):
            raise RuntimeError(f"{unit} is on: first run twinfi disable and twinfi schedule off")
    keep_own_settings()


def tear_down() -> None:
    if RUNTIME:
        restore_own_settings()


runtime = unittest.skipUnless(RUNTIME, SKIP_REASON)


def gateway(hotspot: HotspotJson) -> str:
    address = hotspot["gateway"]
    assert address is not None, "a hostapd hotspot has a gateway"
    return address


class RuntimeCase(unittest.TestCase):
    """twinfi on the lab's radio, the phones off, the computer clean; every test leaves it so."""

    settings: Dict[str, str] = {}  # the profile's settings for every test of the class
    needs: Sequence[str] = ()  # programs beyond those every lab has
    own_address = ""  # this computer's on the hotspot's card, when it is on a Wi-Fi network too

    def setUp(self) -> None:
        missing = [program for program in self.needs if shutil.which(program) is None]
        self.assertEqual(missing, [], "this test needs them installed (tests/runtime/README.md)")
        self.lab = Lab.load()
        self.phones = [Phone(n + 1, iface) for n, iface in enumerate(self.lab.phone_ifs)]
        self.phone = self.phones[0]
        self.twinfi_env: Dict[str, str] = {}
        self.assertEqual(firewall_rules(), [], "an earlier test left firewall rules")
        self.before = Snapshot.take()
        self.addCleanup(scrub, self.lab, self.before)
        self.addCleanup(self.twinfi, "stop", check=False)
        for phone in self.phones:
            self.addCleanup(phone.leave)
        self.configure()

    def service(self, unit: str, on: bool = True) -> None:
        """Start or stop a service of this computer; after the test it runs again, or doesn't, as before."""
        ran = unit_is("active", unit)
        self.addCleanup(run, ["systemctl", "start" if ran else "stop", unit], check=False)
        run(["systemctl", "start" if on else "stop", unit])

    # ── twinfi ────────────────────────────────────────────────────────────────

    def twinfi(self, *args: str, check: bool = True, input: Optional[str] = None) -> subprocess.CompletedProcess[str]:
        # Not from the sources: 0.15.0 and older, when installed, would run what is in the current directory.
        return run([twinfi_binary(), *args], check=check, input=input, env=self.twinfi_env, timeout=120, cwd="/")

    def configure(self, **settings: str) -> None:
        """A new profile: the lab's network on the lab's radio, with the class's settings and ``settings``."""
        shutil.rmtree("/etc/twinfi", ignore_errors=True)
        wanted = {"ssid": SSID, "band": "bg", "interface": self.lab.ap_if, **self.settings, **settings}
        self.twinfi("config", *[arg for key, value in wanted.items() for arg in ("--set", f"{key}={value}")])
        self.twinfi("config", "--password-stdin", input=PASSWORD + "\n")

    def start(self) -> HotspotJson:
        document = cast(StartJson, json_document(self.twinfi("start", "--method", "hostapd", "--json").stdout))
        hotspot = document["hotspot"]
        self.assertEqual(document["method"], "hostapd")
        self.assertEqual(hotspot["ap_interface"], ap_interface(self.lab))
        self.assertEqual(hotspot["ssid"], SSID)
        return hotspot

    def status(self) -> Status:
        return cast(Status, json_document(self.twinfi("status", "--json").stdout))

    def clients(self) -> List[ClientJson]:
        return cast(List[ClientJson], json_document(self.twinfi("clients", "--json").stdout))

    def client(self, mac: str) -> ClientJson:
        listed = self.clients()
        found = [c for c in listed if c["mac"] == mac]
        self.assertEqual(len(found), 1, f"twinfi clients doesn't list {mac} once: {listed}")
        return found[0]

    def stop_and_check(self) -> None:
        """``twinfi stop``: nothing of the hotspot is left, and what it changed is as it was."""
        self.twinfi("stop")
        self.assert_nothing_left()

    def assert_nothing_left(self) -> None:
        left = firewall_rules() + [f"{pid}: {cmd}" for pid, cmd in twinfi_processes().items()] + active_units()
        if Path("/sys/class/net", ap_interface(self.lab)).exists():
            left.append(f"interface {ap_interface(self.lab)}")
        shown = run(["ip", "-o", "addr", "show", "dev", self.lab.ap_if, "scope", "global"]).stdout
        addresses = [address for address in re.findall(r"inet6? (\S+)", shown) if address != self.own_address]
        if addresses:
            left.append(f"addresses on {self.lab.ap_if}: {', '.join(addresses)}")
        left += [i for i in os.listdir("/sys/class/net") if i.endswith("_gu")]
        left += [str(p) for p in RUN_DIR.glob("*") if p.name in ("state.json", "hostapd.psks") or "shared" in p.name]
        left += self.before.differences(Snapshot.take())
        self.assertEqual(left, [], "the hotspot left these behind")
        status = self.status()
        self.assertFalse(status["active"])
        self.assertIsNone(status["hotspot"])

    def hide_iptables(self) -> None:
        """twinfi finds nft but no iptables (or firewalld), as on a system with nftables only."""
        tools = Path(tempfile.mkdtemp(prefix="twinfi-tools-"))
        self.addCleanup(shutil.rmtree, tools, True)
        self.addCleanup(self.twinfi, "stop", check=False)  # before them: it needs them
        for directory in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
            for program in sorted(Path(directory).iterdir()) if Path(directory).is_dir() else []:
                hidden = program.name.startswith(("iptables", "ip6tables", "firewall-cmd"))
                link = tools / program.name
                if not hidden and not link.is_symlink():  # a link may dangle: is_symlink, not exists
                    link.symlink_to(program)
        self.twinfi_env["TWINFI_PATH"] = str(tools)
        # Docker's iptables policy drops forwarded traffic, and twinfi's nftables table
        # can't override another table's drop: twinfi says so in a note. Not under test here.
        policy = run(["iptables", "-S", "FORWARD"]).stdout.splitlines()[0].split()[-1]
        if policy != "ACCEPT":
            run(["iptables", "-P", "FORWARD", "ACCEPT"])
            self.addCleanup(run, ["iptables", "-P", "FORWARD", policy])

    # ── phones ────────────────────────────────────────────────────────────────

    def online(self, phone: Phone, hotspot: HotspotJson, key_mgmt: str = "WPA-PSK") -> Lease:
        """``phone`` joins, gets an address from the hotspot and reaches the fake internet through its NAT."""
        phone.join(key_mgmt=key_mgmt)
        return self.addressed(phone, hotspot)

    def addressed(self, phone: Phone, hotspot: HotspotJson) -> Lease:
        """``phone``, joined, gets an address and reaches the fake internet as this computer."""
        lease = phone.dhcp()
        subnet = hotspot["subnet"]
        assert subnet is not None
        self.assertIn(ipaddress.IPv4Address(lease.ip), ipaddress.IPv4Network(subnet))
        self.assertEqual(lease.router, gateway(hotspot))
        self.assertEqual(lease.dns, [gateway(hotspot)], "devices must ask the hotspot for names")
        self.assertTrue(phone.ping(gateway(hotspot)), f"{phone.name} can't ping the hotspot")
        seen = phone.fetch(self.lab.url(self.lab.server_v4))
        self.assertEqual(seen, self.lab.up_v4, "the fake internet must see this computer's address (NAT)")
        return lease
