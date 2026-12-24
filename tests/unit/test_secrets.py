"""Where secrets may go. A failure here means new code reads or prints a password:
check that it has to, then add it to the list on purpose."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import Iterator, Set, Tuple

from twinfi_cli.cmd import config as config_cmd
from twinfi_cli.config import model

PACKAGE = Path(__file__).resolve().parents[2] / "twinfi_cli"

# Modules that read a password out of a configuration or a saved join.
PASSWORD_READERS = {
    "cmd/config.py",  # --show-password
    "cmd/hotspot.py",  # shows it after start, on a terminal
    "cmd/qr.py",  # the QR code phones scan
    "config/store.py",  # keeps it in the secrets file
    "services/backup.py",  # every one, for `twinfi backup`
    "services/guest.py",  # guests must not have the hotspot's own
    "services/live.py",  # hands it to hostapd again with people's own
    "services/lifecycle.py",  # a profile without one cannot start
    "services/overview.py",  # what phones join
    "services/phone.py",  # the guest network's, for a phone that logged in; never the hotspot's own
    "services/report.py",  # to take them out of a problem report
    "services/starting.py",  # hands it to hostapd or NetworkManager
    "state.py",  # the running network's join details
}


def _modules() -> Iterator[Tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        yield path.relative_to(PACKAGE).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _reads_password(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Load)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "password"
        for node in ast.walk(tree)
    )


def _calls(tree: ast.Module, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
        for node in ast.walk(tree)
    )


class SecretBoundaryTests(unittest.TestCase):
    def test_only_known_modules_read_the_password(self) -> None:
        readers: Set[str] = {name for name, tree in _modules() if _reads_password(tree)}
        self.assertEqual(readers, PASSWORD_READERS)

    def test_one_function_writes_secrets(self) -> None:
        callers = {name for name, tree in _modules() if _calls(tree, "_disclose")}
        self.assertEqual(callers, {"core/output.py"})

    def test_the_public_document_holds_no_secret(self) -> None:
        config = model.normalize({"password": "hunter2hunter2"})
        document = config_cmd.config_json(config)
        self.assertNotIn("password", document)
        self.assertNotIn("join", document)
        self.assertNotIn("hunter2hunter2", repr(document))
