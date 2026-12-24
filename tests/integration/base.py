"""Base class: a fresh fake world + fake toolchain per test, twinfi run in-process as root."""

import io
import json
import os
import signal
import tempfile
import unittest
import unittest.mock as mock
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional, Tuple, cast

from tests.integration import fakeworld
from tests.support import as_root, fixture, isolate_paths, schema_errors
from twinfi_cli import cli
from twinfi_cli import state as state_store
from twinfi_cli.schema import ClientJson, ConfigJson, Detect, HotspotJson, JoinStatus, Status

HOME_24GHZ: fakeworld.Link = {"ssid": "Home", "freq": 2437}
PHONE = "aa:bb:cc:dd:ee:ff"  # a client of the fake hotspot


def alive_pid(pid: str) -> bool:
    """Is the process with this pid (as a pidfile holds it) running?

    A zombie isn't: a daemon is reparented to PID 1, which in a container may
    never reap it after it is killed.
    """
    try:
        status = Path(f"/proc/{int(pid)}/status").read_text()
    except (OSError, ValueError):
        return False
    return "\nState:\tZ" not in status


def alive(pidfile: Path) -> bool:
    """Is the process a pidfile names running?"""
    try:
        return alive_pid(pidfile.read_text())
    except OSError:
        return False


class FakeWorldTestCase(unittest.TestCase):
    phy = "iw/intel_alderlake.txt"
    link: Optional[fakeworld.Link] = HOME_24GHZ
    world_extra: Dict[str, object] = {}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        fakeworld.create(self.root, fixture(self.phy), link=self.link, **self.world_extra)
        fakeworld.install_tools(self.root / "bin")
        isolate_paths(self, self.root)  # fake sysfs lives inside the world root
        as_root(self)
        env = {
            "TWINFI_PATH": str(self.root / "bin"),
            "TWINFI_FAKE_ROOT": str(self.root),
            "TWINFI_SUPERVISOR": "pidfile",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        fakes = mock.patch("twinfi_cli.core.shell.subprocess.run", fakeworld.run_tool)
        fakes.start()
        self.addCleanup(fakes.stop)
        self.addCleanup(self._kill_daemons)

    def _kill_daemons(self) -> None:
        for pidfile in (self.root / "run").glob("*.pid") if (self.root / "run").exists() else []:
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except (ValueError, OSError):
                pass  # the daemon already exited

    # ── helpers ───────────────────────────────────────────────────────────────

    def twinfi(self, *argv: str, stdin: Optional[str] = None) -> Tuple[int, str, str]:
        """Run the real CLI; returns (exit_code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            if stdin is not None:
                stack.enter_context(mock.patch("sys.stdin", io.StringIO(stdin)))
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _json(self, expected: object, *argv: str) -> object:
        """Run a ``--json`` command; its output must match its type in twinfi_cli.schema."""
        code, out, err = self.twinfi(*argv)
        self.assertEqual(code, 0, err)
        data: object = json.loads(out)
        self.assertEqual(schema_errors(data, expected), [], f"twinfi {' '.join(argv)}")
        return data

    def status_json(self) -> Status:
        return cast(Status, self._json(Status, "status", "--json"))

    def hotspot_json(self) -> HotspotJson:
        """``status --json``'s hotspot, which the test expects to be up."""
        hotspot = self.status_json()["hotspot"]
        assert hotspot is not None, "status shows no hotspot"
        return hotspot

    def join_json(self) -> JoinStatus:
        """``config --json --show-password``'s join details."""
        join = self.config_json("--show-password").get("join")
        assert join is not None, "config shows no join details"
        return join

    def detect_json(self) -> Detect:
        return cast(Detect, self._json(Detect, "detect", "--json"))

    def clients_json(self) -> List[ClientJson]:
        return cast(List[ClientJson], self._json(List[ClientJson], "clients", "--json"))

    def config_json(self, *extra: str) -> ConfigJson:
        return cast(ConfigJson, self._json(ConfigJson, "config", "--json", *extra))

    @property
    def world(self) -> fakeworld.World:
        return fakeworld.load(self.root)

    def update_world(self, **changes: object) -> None:
        data: Dict[str, object] = dict(self.world)
        data.update(changes)
        (self.root / "world.json").write_text(json.dumps(data))

    def state(self) -> Optional[state_store.HotspotState]:
        return state_store.load()

    def running(self) -> state_store.HotspotState:
        """The saved state of a hotspot the test expects to be up."""
        st = state_store.load()
        assert st is not None, "no hotspot is running"
        return st
