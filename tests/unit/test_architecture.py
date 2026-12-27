"""The layers in docs/ARCHITECTURE.md, checked: imports point down, and the app
uses only the CLI's pure modules. A failure means an import crosses a layer;
move the code to the layer it belongs in rather than widening the rules."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
CLI = "twinfi_cli"

# Higher numbers may import lower ones and their own layer, never higher ones.
LAYERS: Dict[str, int] = {
    "core": 0,
    "schema": 0,  # the documents' types
    "share": 0,  # Wi-Fi share text and QR code
    "units": 0,  # how quantities are worded
    "config": 1,
    "hw": 1,
    "state": 1,
    "net": 2,
    "services": 3,
    "cmd": 4,
    "cli": 5,
    "legacy": 5,
    "__main__": 5,
}

# The app runs unprivileged and reaches the CLI through pkexec and JSON. In
# process it may use only modules that do no I/O: the documents' types, the
# option values, the share text and the units.
APP_MAY_IMPORT = {
    CLI,
    f"{CLI}.schema",
    f"{CLI}.share",
    f"{CLI}.units",
    f"{CLI}.config.sites",
    f"{CLI}.config.groups",
    f"{CLI}.config.everyday",
    f"{CLI}.config.validate",
    f"{CLI}.config.window",
    f"{CLI}.config.vpnfile",
    f"{CLI}.core.errors",
}


def _modules(package: str) -> Iterator[Tuple[str, Path]]:
    for path in sorted((ROOT / package).rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        yield ".".join(parts), path


def _is_package(path: Path) -> bool:
    return path.name == "__init__.py"


def _exists(module: str) -> bool:
    base = ROOT.joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _imports(module: str, path: Path) -> Set[str]:
    """Absolute names of what ``module`` imports, in functions too; ``from x import y`` is
    ``x.y`` when y is a module."""
    package = module if _is_package(path) else module.rpartition(".")[0]
    found: Set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                source = ".".join([*base, *([node.module] if node.module else [])])
            else:
                source = node.module or ""
            for alias in node.names:
                submodule = f"{source}.{alias.name}"
                found.add(submodule if _exists(submodule) else source)
    return found


def _layer(module: str) -> Optional[int]:
    parts = module.split(".")
    if parts[0] != CLI or len(parts) < 2:
        return None
    return LAYERS[parts[1]]


class LayerTests(unittest.TestCase):
    def test_every_part_of_the_cli_has_a_layer(self) -> None:
        top = {module.split(".")[1] for module, _ in _modules(CLI) if module.count(".") >= 1}
        self.assertEqual(top - {"data"}, set(LAYERS))

    def test_the_cli_imports_point_down(self) -> None:
        upward = []
        for module, path in _modules(CLI):
            own = _layer(module)
            if own is None:
                continue
            for target in _imports(module, path):
                layer = _layer(target)
                if layer is not None and layer > own:
                    upward.append(f"{module} -> {target}")
        self.assertEqual(upward, [])

    def test_commands_look_for_their_settings_once_it_is_their_turn(self) -> None:
        """hotspot.changing() takes the command lock and looks again: they may be lost since cli.main did."""
        for path in sorted((ROOT / CLI / "cmd").glob("*.py")):
            if path.name not in ("backup.py", "nopassword.py", "phone.py"):  # puts them back; files of their own
                self.assertNotIn("command_lock", path.read_text(encoding="utf-8"), path.name)

    def test_the_app_uses_only_pure_cli_modules(self) -> None:
        used = {
            target
            for module, path in _modules("twinfi_gui")
            for target in _imports(module, path)
            if target == CLI or target.startswith(f"{CLI}.")
        }
        self.assertLessEqual(used, APP_MAY_IMPORT, "the app imports CLI code that does I/O")

    def test_the_pure_modules_stay_pure(self) -> None:
        """What the app may import doesn't reach further into the CLI."""
        allowed = APP_MAY_IMPORT
        for module, path in _modules(CLI):
            if module not in APP_MAY_IMPORT:
                continue
            inside = {t for t in _imports(module, path) if t.startswith(f"{CLI}.")}
            with self.subTest(module):
                self.assertLessEqual(inside, allowed)


class PackageTests(unittest.TestCase):
    def test_app_packages_import_nothing(self) -> None:
        """Test discovery imports every package; the Debian build runs it without PyGObject."""
        for init in sorted((ROOT / "twinfi_gui").rglob("__init__.py")):
            tree = ast.parse(init.read_text(encoding="utf-8"))
            imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
            with self.subTest(str(init.relative_to(ROOT))):
                self.assertEqual(imports, [])


class StartUpTests(unittest.TestCase):
    """What a command loads takes longer than what it does, and the app runs one for every click."""

    # For downloads, the page for phones and the watcher; each takes milliseconds to load.
    HEAVY = {"http.client", "urllib.request", "ssl", "email.parser", "tempfile", "twinfi_cli.services.watch"}

    def loaded(self, module: str) -> Set[str]:
        code = f"import sys, json, twinfi_cli.cli, {module}; print(json.dumps(sorted(sys.modules)))"
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
        names: List[str] = json.loads(done.stdout)
        return set(names)

    def test_the_apps_commands_load_nothing_heavy(self) -> None:
        for command in ("status", "usage", "config", "clients", "sites", "groups", "vpn"):
            with self.subTest(command):
                self.assertEqual(self.loaded(f"twinfi_cli.cmd.{command}") & self.HEAVY, set())
