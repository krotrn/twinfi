"""install.sh, the source installer: the commands it writes."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from twinfi_cli import __version__

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install.sh"
if not INSTALL.exists():
    # Distribution package builds (e.g. Debian's pybuild) copy only the package and tests.
    raise unittest.SkipTest("install.sh is not part of this tree")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class LauncherTests(unittest.TestCase):
    def test_nothing_is_loaded_from_the_current_directory(self) -> None:
        """`sudo twinfi` in a folder of downloads must not run a json.py that is there."""
        script = INSTALL.read_text()
        function = re.search(r"^launcher\(\) \{.*?^\}$", script, re.MULTILINE | re.DOTALL)
        assert function is not None, "install.sh has no launcher function"
        self.assertRegex(script, r'(?m)^launcher twinfi_cli\.cli > "\$BIN/twinfi"$')
        self.assertRegex(script, r'(?m)^launcher twinfi_cli\.cli run_everyday > "\$BIN/twinfi-everyday"$')
        self.assertRegex(script, r'(?m)^launcher twinfi_gui\.app > "\$BIN/twinfi-gtk"$')
        with tempfile.TemporaryDirectory() as tmp:
            command, here = Path(tmp) / "twinfi", Path(tmp) / "downloads"
            here.mkdir()
            for name in ("json.py", "argparse.py", "sys.py"):
                (here / name).write_text("raise SystemExit('ran a file from the current directory')\n")
            # Nor from /usr/local/bin, where the command is.
            (command.parent / "json.py").write_text("raise SystemExit('ran a file next to the command')\n")
            (here / "twinfi_cli").mkdir()
            (here / "twinfi_cli" / "__init__.py").write_text("raise SystemExit('ran a file from here')\n")
            wrote = subprocess.run(
                ["bash", "-c", f'LIB="$1"\n{function.group()}\nlauncher twinfi_cli.cli', "bash", str(ROOT)],
                capture_output=True,
                text=True,
                check=True,
            )
            command.write_text(wrote.stdout)
            command.chmod(0o755)
            result = subprocess.run([command, "--version"], cwd=here, capture_output=True, text=True, check=False)
            wrote = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'LIB="$1"\n{function.group()}\nlauncher twinfi_cli.cli run_everyday',
                    "bash",
                    str(ROOT),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            command.write_text(wrote.stdout)
            refused = subprocess.run([command, "--version"], cwd=here, capture_output=True, text=True, check=False)
        self.assertEqual((result.stdout.strip(), result.stderr), (f"twinfi {__version__}", ""))
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("needs the password", refused.stderr)

    def test_the_hardware_check_reads_json_with_the_real_module(self) -> None:
        """It runs as root too, and "python3 -c" looks in the current directory first."""
        for line in (ROOT / "scripts" / "hardware_check.sh").read_text().splitlines():
            self.assertNotRegex(line, r"python3 -[cm]")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class UpdateTests(unittest.TestCase):
    """Run again, it replaces what is there. Ubuntu 26.04's `install` can't do that with /dev/stdin."""

    def test_completions(self) -> None:
        function = re.search(r"^completion\(\) \{.*?^\}$", INSTALL.read_text(), re.MULTILINE | re.DOTALL)
        assert function is not None, "install.sh has no completion function"
        with tempfile.TemporaryDirectory() as tmp:
            command, file = Path(tmp) / "twinfi", Path(tmp) / "completions" / "twinfi"
            for version in ("old and longer", "new"):
                command.write_text(f"#!/bin/sh\necho {version} for $2\n")
                command.chmod(0o755)
                subprocess.run(
                    [
                        "bash",
                        "-euc",
                        f'BIN="$1"\nsay() {{ :; }}\n{function.group()}\ncompletion sh "$2"',
                        "bash",
                        tmp,
                        file,
                    ],
                    check=True,
                )
                self.assertEqual(file.read_text(), f"{version} for sh\n")
                self.assertEqual(file.stat().st_mode & 0o777, 0o644)

    def test_no_file_comes_from_a_pipe(self) -> None:
        for script in (INSTALL, ROOT / "panel" / "install.sh"):
            self.assertNotRegex(script.read_text(), r"install .*/dev/stdin")


if __name__ == "__main__":
    unittest.main()
