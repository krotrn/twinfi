"""End-to-end: every setting to a file, and back, here or on another computer."""

import json
import os
import stat
import unittest.mock as mock
from pathlib import Path
from typing import Dict, List

from tests.integration.base import PHONE, FakeWorldTestCase
from twinfi_cli.config import store, window
from twinfi_cli.core import fsutil, paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.hw import interfaces
from twinfi_cli.services import backup, schedule


class BackupTests(FakeWorldTestCase):
    phy = "iw/ath10k_multichannel.txt"

    def ok(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return out + err

    def saved(self) -> Dict[str, str]:
        """The settings' files."""
        files = (paths.CONFIG_PATH, paths.SECRETS_PATH, paths.PEOPLE_PATH, paths.GUESTS_PATH)
        return {path.name: path.read_text() for path in files if path.exists()}

    def set_up_everything(self) -> str:
        """Settings in each file; the backup of them."""
        self.ok(
            "config", "--set", "ssid=Café 📶", "--set", "interface=wlo1", "--password-stdin", stdin="first password\n"
        )
        self.ok("people", "add", "Ana", "--password-stdin", stdin="anas password\n")
        self.ok("guest", "on", "Visitors", "--password-stdin", stdin="guests password\n")
        self.ok("clients", "name", PHONE, "Mia's phone")
        self.ok("profile", "create", "travel")
        return self.ok("backup", "-")

    def test_to_a_file_and_back(self) -> None:
        self.set_up_everything()
        before, file = self.saved(), self.root / "mine.json"
        with mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid()), "SUDO_GID": str(os.getgid())}):
            self.assertIn("Your passwords are in it", self.ok("backup", str(file)))
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertIn("exists already", self.twinfi("backup", str(file))[2])

        self.ok("config", "--set", "ssid=Other", "--generate-password")
        self.ok("people", "remove", "Ana")
        self.ok("profile", "delete", "travel")
        changed = self.saved()
        self.assertNotIn("Restart the hotspot", self.ok("restore", str(file)))
        self.assertEqual(self.saved(), before)
        self.assertEqual(stat.S_IMODE(paths.BEFORE_RESTORE.stat().st_mode), 0o600)
        self.ok("restore", "--undo")
        self.assertEqual(
            {k: json.loads(v) for k, v in self.saved().items() if k != "people.json"},
            {k: json.loads(v) for k, v in changed.items() if k != "people.json"},
        )
        self.assertEqual(store.load_people("default"), {})

    def test_with_a_hotspot_running(self) -> None:
        document = self.set_up_everything()
        self.ok("config", "--set", "ssid=Other")
        self.ok("start")
        self.assertIn("Restart the hotspot to apply", self.ok("restore", "-", stdin=document))
        self.ok("restart")
        self.assertEqual(self.running().ssid, "Café 📶")

    def test_on_another_computer(self) -> None:
        document = self.set_up_everything().replace('"interface": "wlo1"', '"interface": "wlp9s0"')
        said = self.ok("restore", "-", stdin=document)
        self.assertIn("Profile 'default' was for wlp9s0, which isn't here", said)
        self.assertIsNone(store.load()["interface"])

    def test_the_schedule(self) -> None:
        with (
            mock.patch.object(schedule, "info", return_value={"on": "08:00", "off": "23:00", "days": "mon-fri"}),
        ):
            document = self.ok("backup", "-")
        with mock.patch.object(backup, "detect_init", return_value="openrc"):
            self.assertIn("needs systemd timers", self.ok("restore", "-", stdin=document))
        with (
            mock.patch.object(backup, "detect_init", return_value="systemd"),
            mock.patch.object(schedule, "install") as install,
        ):
            self.ok("restore", "-", stdin=document)
            self.assertEqual(install.call_args[0][0], window.parse("08:00-23:00", "mon-fri"))
            for error in (SetupError("systemd said no"), OSError(30, "Read-only file system")):
                install.side_effect = error
                self.assertIn(str(error)[-9:], self.ok("restore", "-", stdin=document))
        without = json.dumps({**json.loads(document), "schedule": None})
        with (
            mock.patch.object(schedule, "info", return_value={"on": "08:00", "off": "23:00", "days": "mon-fri"}),
            mock.patch.object(schedule, "remove") as remove,
        ):
            self.ok("restore", "-", stdin=without)
        remove.assert_called_once()

    def test_what_is_not_a_backup_changes_nothing(self) -> None:
        good: Dict[str, object] = json.loads(self.set_up_everything())
        before = self.saved()
        config: Dict[str, object] = json.loads(before["config.json"])
        profiles: Dict[str, Dict[str, object]] = json.loads(before["config.json"])["profiles"]
        bad: List[object] = [
            {**config},
            [],
            {**good, "people": 3},
            {**good, "twinfi_backup": 2},
            {**good, "passwords": {"default": "short"}},
            {**good, "people": {"default": {"Ana": "two\nlines\n"}}},
            {**good, "guests": {"default": {"ssid": "Visitors"}}},
            {**good, "schedule": {"on": "25:00", "off": "8", "days": "daily"}},
            {**good, "config": {**config, "profiles": {"default": {**profiles["default"], "ssid": "x\ny"}}}},
            {**good, "config": {**config, "profiles": {"default": {**profiles["default"], "interface": "a b"}}}},
        ]
        for text in ("", "{", *(json.dumps(document) for document in bad)):
            with self.subTest(text[:60]):
                self.assertEqual(self.twinfi("restore", "-", stdin=text)[0], 2)
        self.assertEqual(self.saved(), before)
        self.assertFalse(paths.BEFORE_RESTORE.exists())

    def test_passwords_and_names_that_no_command_takes(self) -> None:
        document = self.set_up_everything()
        for old, new in (
            ("guests password", "first password"),
            ("anas password", "first password"),
            ("anas password", "guests password"),
            ('"travel"', '"$(id)"'),
        ):
            with self.subTest(new):
                self.assertEqual(self.twinfi("restore", "-", stdin=document.replace(old, new))[0], 2)

    def test_the_running_hotspots_profile_stays(self) -> None:
        document = self.ok("backup", "-")
        self.ok("profile", "create", "travel")
        self.ok("profile", "use", "travel")
        self.ok("start")
        self.assertIn("isn't in the backup", self.twinfi("restore", "-", stdin=document)[2])
        self.ok("stop")
        self.ok("restore", "-", stdin=document)

    def test_twice_the_same_leaves_the_undo(self) -> None:
        document = self.set_up_everything()
        self.ok("config", "--set", "ssid=Mine", "--set", "interface=wlo1")
        for _ in range(2):
            self.ok("restore", "-", stdin=document)
        with mock.patch.object(interfaces, "list_wifi_interfaces", return_value=[]):  # its card isn't plugged in now
            self.ok("restore", "--undo")
        self.assertEqual((store.load()["ssid"], store.load()["interface"]), ("Mine", "wlo1"))

    def test_damaged_settings(self) -> None:
        document = self.set_up_everything()
        for damage in (b"\xff\xfe", b"[]", b"{"):
            paths.PEOPLE_PATH.write_bytes(damage)
            self.assertIn("is damaged", self.twinfi("backup", "-")[2])
        self.ok("restore", "-", stdin=document)
        self.assertEqual(store.load_people("default"), {"Ana": "anas password"})

    def test_printed_alone(self) -> None:
        paths.LEGACY_CONFIG_DIR.mkdir()  # which the first command moves, and says so
        (paths.LEGACY_CONFIG_DIR / "config.json").write_text("{}")
        code, out, err = self.twinfi("backup", "-")
        self.assertEqual((code, json.loads(out)["twinfi_backup"]), (0, 1))
        self.assertIn("Moved the apsta settings", err)

    def test_a_usb_stick_without_owners(self) -> None:
        with (
            mock.patch.dict(os.environ, {"SUDO_UID": "1000", "SUDO_GID": "1000"}),
            mock.patch("twinfi_cli.cmd.backup.os.fchown", side_effect=PermissionError(1, "Operation not permitted")),
        ):
            self.assertIn("belongs to root", self.ok("backup", str(self.root / "stick.json")))
        self.assertTrue((self.root / "stick.json").read_text())

    def test_files_that_cannot_be_used(self) -> None:
        self.assertIn("nothing to undo", self.twinfi("restore", "--undo")[2])
        self.assertIn("no such file", self.twinfi("restore", str(self.root / "none"))[2])
        self.assertIn("Could not read", self.twinfi("restore", str(self.root))[2])
        self.assertIn("Missing", self.twinfi("restore")[2])
        self.assertIn("Could not write", self.twinfi("backup", str(self.root / "none" / "x"))[2])
        binary = self.root / "binary"
        binary.write_bytes(b"\xff\xfe")
        self.assertIn("not text", self.twinfi("restore", str(binary))[2])
        with mock.patch("twinfi_cli.cmd.backup.os.fdopen", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left", self.twinfi("backup", str(self.root / "full"))[2])
        self.assertFalse((self.root / "full").exists())

    def test_a_full_disk_half_way_changes_nothing(self) -> None:
        document = self.set_up_everything()
        paths.GUESTS_PATH.unlink()
        self.ok("config", "--set", "ssid=Other")
        before, write = self.saved(), fsutil.atomic_write
        full = [paths.CONFIG_DIR / "config.json.new"]

        def failing(path: Path, text: str, mode: int = 0o644) -> None:
            if path in full:
                full.clear()
                raise OSError(28, "No space left on device")
            write(path, text, mode)

        with mock.patch.object(fsutil, "atomic_write", side_effect=failing):
            self.assertIn("They are as they were", self.twinfi("restore", "-", stdin=document)[2])
        self.assertEqual(list(paths.CONFIG_DIR.glob("*.new")), [])
        self.assertFalse(paths.BEFORE_RESTORE.exists())
        self.assertEqual(self.saved(), before)
