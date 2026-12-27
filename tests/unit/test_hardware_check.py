"""What scripts/hardware_check.sh takes for something the hotspot left behind."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from twinfi_cli.core import paths

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hardware_check.sh"
if not SCRIPT.exists():
    raise unittest.SkipTest("needs the repository (scripts/)")  # package builds run the tests without it
SNAPSHOT = """set -uo pipefail; eval "$(sed -n '/^snapshot() {$/,/^}$/p' "$1")"; snapshot"""


class LeftBehindTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.run_dir = Path(folder.name) / "twinfi"

    def listed(self) -> str:
        """What the snapshot says is in twinfi's run directory."""
        env = {**os.environ, "TWINFI_RUN_DIR": str(self.run_dir)}
        shown = subprocess.run(
            ["bash", "-c", SNAPSHOT, "bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=20
        ).stdout
        return shown.partition("-- /run/twinfi:\n")[2].partition("-- NM runtime conf")[0]

    def test_what_twinfi_keeps_until_a_reboot_is_not_left_behind(self) -> None:
        """The first hotspot since the computer started makes these: that is no failed cleanup."""
        self.assertEqual(self.listed(), "(none)\n")
        self.run_dir.mkdir()
        self.assertEqual(self.listed(), "(none)\n")
        kept = (paths.LOCK_PATH, paths.STOP_REQUEST, paths.HISTORY_LOCK, paths.HISTORY_PENDING)
        for name in (*(path.name for path in kept), "vpn-1234.lock"):
            (self.run_dir / name).touch()
        self.assertEqual(self.listed(), "(none)\n")

    def test_the_rest_is(self) -> None:
        self.run_dir.mkdir()
        left = sorted(path.name for path in (paths.STATE_PATH, paths.HOSTAPD_CONF, paths.PHONE_PORT_SHARED))
        for name in (*left, paths.LOCK_PATH.name):
            (self.run_dir / name).touch()
        self.assertEqual(sorted(self.listed().split()), left)


if __name__ == "__main__":
    unittest.main()
