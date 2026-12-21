"""The real hotspot on virtual WiFi radios (mac80211_hwsim): phones join, get addresses and reach
a fake internet through it, and stop leaves the system as it was.

Needs root, the lab of setup.sh, and TWINFI_RUNTIME=1; skipped everywhere else
(``make check``, the CI test job). See tests/runtime/README.md.
"""

from __future__ import annotations

import os
import shutil
import unittest
from pathlib import Path
from typing import Optional

from tests.runtime.lab import ENV_FILE, LAB_DIR, PASSWORD, Lab, Phone, run

RUNTIME = os.environ.get("TWINFI_RUNTIME") == "1"
SKIP_REASON = "runtime tests: set TWINFI_RUNTIME=1 and run as root in the lab of tests/runtime/setup.sh"


def setUpModule() -> None:
    if not RUNTIME:
        return
    # Asked for, so a lab that isn't there is an error, not a skip.
    if os.geteuid() != 0:
        raise RuntimeError("TWINFI_RUNTIME=1: the runtime tests need root")
    if not ENV_FILE.exists():
        raise RuntimeError(f"TWINFI_RUNTIME=1 but {ENV_FILE} is missing: run tests/runtime/setup.sh first")


@unittest.skipUnless(RUNTIME, SKIP_REASON)
class LabTest(unittest.TestCase):
    """The lab itself works: a phone joins a plain hostapd on the hotspot's radio.

    When this fails, the environment is broken, not twinfi.
    """

    def setUp(self) -> None:
        self.lab = Lab.load()
        self.phone = Phone(1, self.lab.phone_ifs[0])
        self.addCleanup(self.phone.leave)
        self.hostapd_pid: Optional[int] = None
        self.addCleanup(self._stop_hostapd)

    def _stop_hostapd(self) -> None:
        pidfile = LAB_DIR / "lab-hostapd.pid"
        if pidfile.exists():
            run(["kill", pidfile.read_text(encoding="utf-8").strip()], check=False)
            pidfile.unlink()
        run(["ip", "addr", "flush", "dev", self.lab.ap_if], check=False)
        run(["ip", "link", "set", self.lab.ap_if, "down"], check=False)
        run(["iw", "dev", self.lab.ap_if, "set", "type", "managed"], check=False)

    def test_a_phone_joins_a_plain_hostapd_and_reaches_it(self) -> None:
        conf = LAB_DIR / "lab-hostapd.conf"
        conf.write_text(
            f"interface={self.lab.ap_if}\n"
            "driver=nl80211\n"
            f"ctrl_interface={LAB_DIR / 'lab-hostapd'}\n"
            "ssid=twinfi-lab-check\n"
            "hw_mode=g\n"
            "channel=1\n"
            "wpa=2\n"
            f"wpa_passphrase={PASSWORD}\n"
            "wpa_key_mgmt=WPA-PSK\n"
            "rsn_pairwise=CCMP\n",
            encoding="utf-8",
        )
        log = LAB_DIR / "lab-hostapd.log"
        run(["hostapd", "-B", "-P", str(LAB_DIR / "lab-hostapd.pid"), "-f", str(log), str(conf)])
        run(["ip", "addr", "add", "10.99.0.1/24", "dev", self.lab.ap_if])

        self.phone.join("twinfi-lab-check", PASSWORD)
        run(["ip", "-n", self.phone.ns, "addr", "add", "10.99.0.2/24", "dev", self.phone.iface])

        self.assertTrue(self.phone.ping("10.99.0.1"), "the phone can't reach the access point over the air")
        self.assertEqual(self.phone.wpa_status().get("key_mgmt"), "WPA2-PSK")


def tearDownModule() -> None:
    if RUNTIME:
        shutil.rmtree(Path(LAB_DIR / "lab-hostapd"), ignore_errors=True)
