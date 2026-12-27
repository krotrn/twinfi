"""End-to-end: `twinfi report`, a file to attach to an issue that gives no one away."""

import json
import os
import re
import stat
import unittest.mock as mock
from pathlib import Path
from typing import Sequence

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.services import nopassword, report


class ReportTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def ok(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return out

    def set_up(self) -> None:
        self.ok("config", "--set", "ssid=Karans Café", "--password-stdin", stdin="first password\n")
        self.ok("people", "add", "Ana", "--password-stdin", stdin="anas password\n")
        self.ok("guest", "on", "Visitors", "--password-stdin", stdin="guests password\n")
        self.ok("clients", "name", PHONE, "Mia's phone")
        self.ok("groups", "add", "Kids", PHONE)
        self.ok("sites", "block", "secret.example")
        self.ok("profile", "create", "travel")

    def test_all_of_it_and_no_one_in_it(self) -> None:
        self.set_up()
        self.ok("start")
        paths.LOG_PATH.write_text('{"message": "Named aa:bb:cc:dd:ee:ff Mia\'s phone; joined Home"}\n')
        with (
            mock.patch.dict(os.environ, {"SUDO_USER": "karan"}),
            mock.patch("platform.node", return_value="karans-laptop.lan"),
            mock.patch.object(report, "_journal", return_value="karans-laptop karan: SSID='Home'"),
        ):
            text = self.ok("report", "-")
        for private in (
            "first password",
            "anas password",
            "guests password",
            "Karans",
            "Ana",
            "Visitors",
            "Mia",
            "Kids",
            "secret.example",
            "travel",
            "karan",
            "Home",
            PHONE,
        ):
            self.assertNotIn(private, text)
        self.assertEqual(re.findall(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", text), [])
        for useful in ("===== status =====", '"method": "hostapd"', "===== detect =====", '"ap_sta"', "#channels <= 2"):
            self.assertIn(useful, text)
        # The same device in each part.
        self.assertRegex(text, r"Named (<mac \d+>) <name \d+>; joined <network \d+>")
        document = text.split("===== status =====\n")[1].split("\n=====")[0]
        self.assertIsInstance(json.loads(document), dict)
        self.assertIn("hostapd: hostapd v2.11\ndnsmasq: Dnsmasq version 2.91", text)

    def test_a_file_of_ones_own(self) -> None:
        with mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid()), "SUDO_GID": str(os.getgid())}):
            file = self.root / "report.txt"
            code, out, err = self.twinfi("report", str(file))
        self.assertEqual((code, stat.S_IMODE(file.stat().st_mode)), (0, 0o600), err)
        self.assertIn("Read it before you share it", out + err)
        self.assertIn("issues/new?template=bug_report.yml", out)
        self.assertIn("exists already", self.twinfi("report", str(file))[2])

    def test_a_name_for_each_report(self) -> None:
        here = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, here)
        self.ok("report")
        (made,) = self.root.glob("twinfi-report-*.txt")
        self.assertRegex(made.name, r"^twinfi-report-\d{4}-\d\d-\d\d-\d{6}\.txt$")

    def test_what_fails_is_said_and_the_rest_is_there(self) -> None:
        """A report is for when things don't work."""
        paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        paths.CONFIG_PATH.write_text("{broken")
        with (
            mock.patch("twinfi_cli.services.detect.report", side_effect=SetupError("no card")),
            mock.patch("twinfi_cli.services.overview.status", side_effect=ValueError("odd")),
        ):
            text = self.ok("report", "-")
        self.assertIn("===== detect =====\n(failed: no card)", text)
        self.assertIn("===== status =====\n(failed: ValueError: odd)", text)
        self.assertIn("===== iw phy =====\nWiphy", text)

    def test_names_it_cannot_know(self) -> None:
        """Then what may hold them stays out."""
        paths.LOG_PATH.write_text("Mia\n")
        with mock.patch("twinfi_cli.config.store.load", side_effect=OSError(5, "Input/output error")):
            text = self.ok("report", "-")
        self.assertNotIn("Mia", text)
        self.assertIn("===== log =====\n(left out: twinfi couldn't read which names to take out:", text)
        self.assertIn("===== iw phy =====\nWiphy", text)

    def test_a_computer_where_everything_hangs(self) -> None:
        with mock.patch.object(report, "ENOUGH_SECONDS", 0):
            text = self.ok("report", "-")
        self.assertIn("===== iw phy =====\n(left out: the parts before it took too long)", text)
        self.assertIn("===== system =====\ntwinfi:", text)

    def test_saved_networks_but_not_interfaces(self) -> None:
        paths.SYSFS_NET.mkdir(parents=True, exist_ok=True)
        (paths.SYSFS_NET / "docker0").mkdir()

        def run(argv: Sequence[str], **_: object) -> shell.Result:
            out = {"NAME,UUID,TYPE": "docker0:u1:bridge\nA:b:u2:802-11-wireless\nOffice VPN:u3:vpn\n"}
            out["802-11-wireless.ssid"] = "Netgear42\n"
            return shell.Result(argv, 0, out.get(argv[4], ""), "")

        with mock.patch.object(shell, "run", side_effect=run):
            self.assertEqual(report._saved_networks(), ["A:b", "Office VPN", "Netgear42"])

    def test_who_asked(self) -> None:
        with mock.patch.dict(os.environ, {"SUDO_USER": "karan"}):
            self.assertEqual(nopassword.who_ran_it(), "karan")
        with mock.patch.dict(os.environ, {"SUDO_USER": "", "PKEXEC_UID": "0"}):
            self.assertEqual(nopassword.who_ran_it(), "root")
        with mock.patch.dict(os.environ, {"SUDO_USER": "", "PKEXEC_UID": "987654"}):
            self.assertEqual(nopassword.who_ran_it(), "")

    def test_the_log_is_easy_to_read(self) -> None:
        self.write_log('{"ts": "T", "level": "WARN", "event": "warn", "message": "a\\nb"}\nnot json\n')
        self.assertIn("===== log =====\nT WARN a\nb\nnot json\n", self.ok("report", "-"))

    def write_log(self, text: str) -> None:
        paths.LOG_PATH.write_text(text)

    def test_what_a_card_can_do_is_not_cut(self) -> None:
        with mock.patch.object(report, "MAX_LINES", 3):
            self.assertIn("===== iw phy =====\nWiphy", self.ok("report", "-"))

    def test_long_parts_keep_their_end(self) -> None:
        paths.LOG_PATH.write_text("".join(f"line {n}\n" for n in range(5000)))
        text = self.ok("report", "-")
        self.assertIn("line 4999", text)
        self.assertNotIn("line 1000\n", text)
        self.assertRegex(text, r"\(\d+ earlier lines left out\)")

    def test_only_root_can(self) -> None:
        with mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(self.twinfi("report", "-")[0], 4)


class JournalTests(FakeWorldTestCase):
    def test_only_lines_about_wifi_of_the_kernels(self) -> None:
        asked = []

        def run(argv: Sequence[str], **_: object) -> shell.Result:
            asked.append(list(argv))
            kernel = "usb 1-1: new device\nath10k_pci 0000:02:00.0: firmware crashed!\nwlo1: associated\n"
            return shell.Result(argv, 0, kernel if "-k" in argv else "", "")

        with mock.patch.object(shell, "run", side_effect=run):
            text = report._kernel(["wlo1"])
        self.assertEqual(text, "ath10k_pci 0000:02:00.0: firmware crashed!\nwlo1: associated")
        self.assertIn("--no-hostname", asked[0])
        failed = shell.Result(["journalctl"], 127, "", "journalctl: command not found")
        with mock.patch.object(shell, "run", return_value=failed):
            self.assertEqual(report._kernel([]), "(failed: journalctl: command not found)")
