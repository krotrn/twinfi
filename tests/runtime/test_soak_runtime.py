"""A hotspot that runs for hours, with phones that come and go: nothing of it may grow meanwhile.

$TWINFI_RT_SOAK is for how many minutes (default: 10). The Weekly workflow runs it for hours.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Dict, List

from tests.runtime.case import RuntimeCase, gateway, runtime, set_up, tear_down
from tests.runtime.lab import RUN_DIR, firewall_rules, twinfi_processes, unit_is, wait_until
from twinfi_cli.schema import HotspotJson

setUpModule = set_up
tearDownModule = tear_down

MINUTES = float(os.environ.get("TWINFI_RT_SOAK") or 10)
SERVICE = "twinfi.service"
MEMORY = 4096  # KiB a program may grow by: Python's and the C library's own ups and downs
FEW = 5  # open files, threads, rules and lines of a log that may come and go


def service_pid() -> int:
    """Of the service's ``twinfi run``."""
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            words = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue  # it exited meanwhile
        if b"run" in words and b"--wait-sta" in words:
            return int(entry.name)
    raise AssertionError("the service's twinfi doesn't run")


def of_process(pid: int) -> Dict[str, int]:
    """Its memory that no other program shares (KiB), open files and threads."""
    folder = Path("/proc", str(pid))
    lines = (folder / "smaps_rollup").read_text(encoding="utf-8").splitlines()
    memory = sum(int(line.split()[1]) for line in lines if line.startswith("Private_"))
    return {
        "memory": memory,
        "files": len(list((folder / "fd").iterdir())),
        "threads": len(list((folder / "task").iterdir())),
    }


@runtime
class SoakTest(RuntimeCase):
    settings = {"method": "hostapd"}

    def hotspot(self) -> HotspotJson:
        found = self.status()["hotspot"]
        assert found is not None, "no hotspot runs"
        return found

    def programs(self) -> Dict[str, int]:
        """hostapd, dnsmasq and the service, by name."""
        found = {
            Path(command.split()[0]).name: pid for pid, command in sorted(twinfi_processes().items(), reverse=True)
        }
        return {**found, "twinfi": service_pid()}

    def measure(self) -> Dict[str, int]:
        found = {"rules": len(firewall_rules()), "run files": sum(1 for path in RUN_DIR.rglob("*") if path.is_file())}
        for name, pid in self.programs().items():
            for what, amount in of_process(pid).items():
                found[f"{name} {what}"] = amount
        return found

    def round(self, number: int) -> None:
        """A minute or so of what a hotspot sees: two phones join, use it, are limited and paused, and leave."""
        hotspot = self.hotspot()
        url = self.lab.url(self.lab.server_v4)
        for phone in self.phones:
            phone.join()
            self.assertEqual(phone.dhcp().router, gateway(hotspot))
            self.assertEqual(phone.fetch(url), self.lab.up_v4, f"round {number}")
        mac = self.phone.mac
        self.assertEqual(len(self.clients()), 2)
        self.twinfi("clients", "limit", mac, "20000")
        self.twinfi("clients", "pause", mac)
        self.assertIsNone(self.phone.fetch_or_none(url))
        self.twinfi("clients", "resume", mac)
        self.twinfi("clients", "unlimit", mac)
        self.assertEqual(self.phone.fetch(url), self.lab.up_v4, f"round {number}")
        for phone in self.phones:
            phone.leave()

    def test_nothing_grows(self) -> None:
        self.addCleanup(self.twinfi, "disable", check=False)
        self.twinfi("enable")
        wait_until(lambda: self.status()["active"], 90, "the service to start the hotspot")
        started, pids = self.hotspot()["started_at"], self.programs()
        begins = time.monotonic()
        samples: List[Dict[str, int]] = []
        rounds = 0
        while time.monotonic() - begins < MINUTES * 60 or len(samples) < 6:
            rounds += 1
            self.round(rounds)
            samples.append(self.measure())
            if rounds % 10 == 1:
                print(f"\n{(time.monotonic() - begins) / 60:.0f} min, round {rounds}: {samples[-1]}", flush=True)
        self.assertEqual(self.hotspot()["started_at"], started, "it was started again meanwhile")
        self.assertEqual(self.programs(), pids, "one of its programs ended and was started again")
        self.assertTrue(unit_is("active", SERVICE))

        # From after the first third, when every program has seen everything once, to the last ones.
        third = max(1, len(samples) // 3)
        grown = []
        for what in samples[0]:
            before = max(sample[what] for sample in samples[: third + 1])
            after = min(sample[what] for sample in samples[-third:])
            if after - before > (MEMORY if what.endswith("memory") else FEW):
                grown.append(f"{what}: {before} → {after}")
        self.assertEqual(grown, [], f"these grew in {rounds} rounds")
        self.twinfi("disable")
        self.stop_and_check()
