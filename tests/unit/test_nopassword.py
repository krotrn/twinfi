"""Everyday actions without a password: which they are, and whom the system's rule lets do them."""

from __future__ import annotations

import io
import json
import os
import pwd
import re
import unittest
import unittest.mock as mock
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr
from pathlib import Path
from typing import Tuple

from tests.support import as_root, isolate_paths, start_patch
from twinfi_cli import cli
from twinfi_cli.cmd.registry import build_parser
from twinfi_cli.config.everyday import is_everyday
from twinfi_cli.core import fsutil, paths
from twinfi_cli.core.errors import TwinfiError
from twinfi_cli.services import nopassword

POLICY = Path(cli.__file__).parent / "data" / "com.github.twinfi.policy"
EXEC_PATH = "org.freedesktop.policykit.exec.path"

EVERYDAY = (
    "start",
    "start --allow-disconnect",
    "stop",
    "restart",
    "clients pause tv",
    "clients resume tv",
    "clients disconnect tv --block",
    "clients unblock tv",
    "clients limit tv 500",
    "clients unlimit tv",
    "clients cap tv 1GB",
    "clients uncap tv",
    "clients screentime tv 2h",
    "clients downtime tv 21:00-07:00 --days mon-fri",
    "clients guest tv 3h",
    "clients address tv",
    "clients name -- aa:bb:cc:dd:ee:ff -Mia",
    "groups pause -- Kids",
    "groups block -- Kids tiktok",
    "sites block tiktok --device tv",
    "sites ads on",
    "vpn on --only tv",
    "vpn on --all -- wg0",
    "vpn off",
    "vpn connect --log work",
    "vpn disconnect work",
    "guest off",
    "profile use travel",
)

# They show or change passwords, read files, open the computer to the internet, or reach past the hotspot.
NOT_EVERYDAY = (
    "",
    "start --ssid=Mine",
    "start --ssid Mine",
    "start --password-stdin",
    "start --pass",  # argparse knows an option by its beginning
    "start --resume",
    "start --",
    "stop --for-resume",
    "stop now",
    "run",
    "config --set ssid=Mine",
    "config --json --show-password",
    "--json stop",
    "people add -- Ana",
    "people show Ana",
    "guest on",
    "guest show",
    "phone on",
    "phone password",
    "phone serve",
    "vpn",
    "vpn import -",
    "vpn delete work",
    "vpn --json connect work",
    "vpn connect --username me",
    "clients",
    "clients forward tv 22",
    "clients unforward 22",
    "clients disconnect tv --blo",
    "clients -- pause tv",
    "profile create x",
    "profile delete x",
    "schedule off",
    "enable",
    "disable",
    "backup -",
    "restore -",
    "report -",
    "update",
    "uninstall --yes",
    "no-password on",
    "completion bash",
    "stopp",
)


class EverydayTests(unittest.TestCase):
    def test_what_is(self) -> None:
        for line in EVERYDAY:
            with self.subTest(line):
                self.assertTrue(is_everyday(line.split()))
                build_parser().parse_args(line.split())  # it is a command

    def test_what_is_not(self) -> None:
        for line in NOT_EVERYDAY:
            with self.subTest(line):
                self.assertFalse(is_everyday(line.split()))

    def test_the_program_does_nothing_else(self) -> None:
        for line in NOT_EVERYDAY:
            with self.subTest(line), mock.patch.object(cli, "main") as main, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.everyday(line.split()), 1)
                main.assert_not_called()
                self.assertIn("needs the password", err.getvalue())

    def test_the_program_does_these_as_twinfi_does(self) -> None:
        with mock.patch.object(cli, "main", return_value=3) as main:
            self.assertEqual(cli.everyday(["clients", "pause", "tv"]), 3)
            main.assert_called_once_with(["clients", "pause", "tv"])
        with mock.patch.object(cli, "everyday", return_value=4) as everyday, mock.patch("sys.argv", ["x", "stop"]):
            with self.assertRaises(SystemExit) as ended:
                cli.run_everyday()
            self.assertEqual(ended.exception.code, 4)
            everyday.assert_called_once_with(["stop"])


class PolicyTests(unittest.TestCase):
    def test_each_program_has_its_own_action_and_both_ask_by_default(self) -> None:
        """An action for a command of twinfi's (exec.argv1) would do too, but polkit 0.105 (Ubuntu 22.04)
        doesn't know those: there, the rule could let every command through."""
        found = {}
        for action in ET.parse(POLICY).getroot().iter("action"):
            notes = {str(note.get("key")): note.text for note in action.iter("annotate")}
            self.assertEqual(set(notes), {EXEC_PATH})
            found[action.get("id")] = notes[EXEC_PATH]
            defaults = {each.tag: each.text for each in action.iter() if each.tag.startswith("allow_")}
            self.assertEqual(
                defaults,
                {"allow_any": "auth_admin", "allow_inactive": "auth_admin", "allow_active": "auth_admin_keep"},
            )
        self.assertEqual(
            found, {"com.github.twinfi.manage": "/usr/bin/twinfi", nopassword.ACTION: "/usr/bin/twinfi-everyday"}
        )


class RuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = isolate_paths(self)
        self.rules, self.old, self.policy = paths.POLKIT_RULES, paths.POLKIT_OLD_RULES, paths.POLKIT_POLICY
        self.rules.mkdir(parents=True)
        self.policy.write_text(POLICY.read_text())
        users = {name: mock.Mock(pw_name=name, pw_uid=uid) for name, uid in (("mia", 1000), ("ben", 1001), ("root", 0))}
        users["we;ird"] = mock.Mock(pw_name="we;ird", pw_uid=1002)
        by_id = {user.pw_uid: user for user in users.values()}
        for name, table in (("getpwnam", users), ("getpwuid", by_id)):
            start_patch(self, mock.patch.object(pwd, name, side_effect=table.__getitem__))

    def on_for(self, uid: int) -> bool:
        with mock.patch.object(os, "getuid", return_value=uid):
            return nopassword.is_on()

    def test_only_who_it_is_on_for(self) -> None:
        self.assertFalse(self.on_for(1000))
        nopassword.allow("mia")
        self.assertEqual((self.on_for(1000), self.on_for(1001)), (True, False))
        rule = (self.rules / "49-twinfi.rules").read_text()
        self.assertIn('["mia"].indexOf(subject.user)', rule)
        self.assertIn(f'action.id == "{nopassword.ACTION}"', rule)
        self.assertTrue("subject.local" in rule and "subject.active" in rule)
        self.assertNotIn("manage", rule)
        self.assertEqual((self.rules / "49-twinfi.rules").stat().st_mode & 0o777, 0o644)  # polkitd isn't root
        self.assertFalse(self.old.exists())

        nopassword.allow("ben")
        nopassword.allow("ben")
        self.assertIn('["ben", "mia"]', (self.rules / "49-twinfi.rules").read_text())
        self.assertTrue(nopassword.forbid("mia"))
        self.assertEqual((self.on_for(1000), self.on_for(1001)), (False, True))
        self.assertIn('["ben"]', (self.rules / "49-twinfi.rules").read_text())
        self.assertFalse(nopassword.forbid("mia"))
        nopassword.forbid("ben")
        self.assertEqual(list(self.rules.iterdir()), [])
        self.assertFalse(paths.NO_PASSWORD.exists())

    def test_polkit_before_it_had_rules(self) -> None:
        self.rules.rmdir()
        self.old.mkdir()
        nopassword.allow("mia")
        text = (self.old / "50-local.d" / "twinfi.pkla").read_text()
        self.assertIn(f"Identity=unix-user:mia\nAction={nopassword.ACTION}\n", text)
        self.assertRegex(text, "ResultAny=auth_admin\nResultInactive=auth_admin\nResultActive=yes\n")
        nopassword.remove()
        self.assertEqual(list((self.old / "50-local.d").iterdir()), [])
        nopassword.remove()

    def test_who_cannot_have_it(self) -> None:
        for name in ("root", "we;ird", "nobody-here", "", "a\nb"):
            with self.subTest(name), self.assertRaises(TwinfiError):
                nopassword.allow(name)
        self.assertEqual(list(self.rules.iterdir()), [])

    def test_where_it_cannot_work(self) -> None:
        """A rule for an action that isn't there does nothing; the switch would be a lie."""
        self.policy.write_text("<policyconfig/>")
        with self.assertRaisesRegex(TwinfiError, "polkit"):
            nopassword.allow("mia")
        self.policy.unlink()
        with self.assertRaisesRegex(TwinfiError, "polkit"):
            nopassword.allow("mia")
        self.policy.write_text(POLICY.read_text())
        self.rules.rmdir()
        with self.assertRaisesRegex(TwinfiError, "polkit"):
            nopassword.allow("mia")
        self.assertFalse(paths.NO_PASSWORD.exists())

    def test_not_on_nixos(self) -> None:
        with mock.patch.object(paths, "NIXOS", self.root), self.assertRaisesRegex(TwinfiError, "NixOS"):
            nopassword.allow("mia")

    def test_a_rule_that_cannot_be_written(self) -> None:
        with mock.patch.object(fsutil, "atomic_write", side_effect=OSError(30, "Read-only file system")):
            with self.assertRaisesRegex(TwinfiError, "Read-only file system"):
                nopassword.allow("mia")
        self.assertFalse(self.on_for(1000))

    def test_a_damaged_list_is_nobody(self) -> None:
        for text in ("{", "[]", '{"users": "mia"}', '{"users": [5]}'):
            paths.NO_PASSWORD.parent.mkdir(exist_ok=True)
            paths.NO_PASSWORD.write_text(text)
            self.assertFalse(self.on_for(1000))

    def run_command(self, *argv: str, **environ: str) -> Tuple[int, str]:
        env = {name: value for name, value in os.environ.items() if name not in ("SUDO_USER", "PKEXEC_UID")}
        out = io.StringIO()
        as_root(self)
        with mock.patch.dict(os.environ, {**env, **environ}, clear=True):
            with mock.patch("sys.stdout", out), redirect_stderr(out):
                code = cli.main(["no-password", *argv])
        return code, re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())

    def test_the_command_is_for_who_ran_it(self) -> None:
        code, said = self.run_command("on", PKEXEC_UID="1000")
        self.assertEqual(code, 0, said)
        self.assertEqual(json.loads(paths.NO_PASSWORD.read_text()), {"users": ["mia"]})
        self.assertIn("mia", self.run_command("show")[1])
        self.assertEqual(self.run_command("on", SUDO_USER="ben")[0], 0)
        self.assertEqual(self.run_command("off", "mia", SUDO_USER="ben")[0], 0)
        self.assertEqual(json.loads(paths.NO_PASSWORD.read_text()), {"users": ["ben"]})
        self.assertEqual(self.run_command("off", SUDO_USER="ben")[0], 0)
        self.assertIn("password", self.run_command()[1])
        code, said = self.run_command("on")  # a root shell: whose?
        self.assertEqual(code, 2, said)
        self.assertIn("twinfi no-password on USER", said)

    def test_the_command_needs_root(self) -> None:
        with mock.patch.object(os, "geteuid", return_value=1000), redirect_stderr(io.StringIO()) as err:
            self.assertNotEqual(cli.main(["no-password", "on"]), 0)
        self.assertIn("root", err.getvalue())


if __name__ == "__main__":
    unittest.main()
