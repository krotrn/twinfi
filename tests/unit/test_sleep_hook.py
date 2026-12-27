"""twinfi_cli/data/twinfi-sleep after waking, with stand-ins for the programs it runs."""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2] / "twinfi_cli" / "data" / "twinfi-sleep"
START = "start --resume --wait-sta 30"


class WakeTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.calls = self.root / "calls"
        self.program("twinfi", f'echo "twinfi $*" >> "{self.calls}"')
        self.program("systemctl", "exit 3")  # no service watches
        (self.root / "resume-pending").write_text("{}", encoding="utf-8")

    def program(self, name: str, does: str) -> None:
        path = self.root / name
        path.write_text(f"#!/bin/sh\n{does}\n", encoding="utf-8")
        path.chmod(0o755)

    def wake(self) -> str:
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "TWINFI_RUN_DIR": str(self.root)}
        subprocess.run(["sh", str(HOOK), "post"], env=env, check=True, timeout=10)
        for _ in range(50):  # it doesn't wait for the start
            if self.calls.exists() and self.calls.read_text(encoding="utf-8"):
                break
            time.sleep(0.1)
        return self.calls.read_text(encoding="utf-8") if self.calls.exists() else ""

    def test_systemd_starts_it_outside_the_hook(self) -> None:
        self.program("systemd-run", f'echo "systemd-run $*" >> "{self.calls}"')
        calls = self.wake()
        self.assertIn(START, calls)
        self.assertEqual([line.split()[0] for line in calls.splitlines()], ["systemd-run"])

    def test_systemd_is_installed_but_another_init_runs(self) -> None:
        self.program("systemd-run", "exit 1")
        self.assertEqual(self.wake(), f"twinfi {START}\n")

    def test_nothing_to_resume(self) -> None:
        (self.root / "resume-pending").unlink()
        self.program("systemd-run", f'echo "systemd-run $*" >> "{self.calls}"')
        subprocess.run(
            ["sh", str(HOOK), "post"],
            env={"PATH": f"{self.root}:{os.environ['PATH']}", "TWINFI_RUN_DIR": str(self.root)},
        )
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
