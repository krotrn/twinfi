"""Fakes and fixtures for the service-layer tests."""

import unittest
import unittest.mock as mock
from typing import Callable, Optional

from tests.support import as_root, isolate_paths
from tests.support import make_state as support_state
from twinfi_cli import state as state_store
from twinfi_cli.core.errors import SetupError
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.hw.interfaces import StaLink, WifiInterface
from twinfi_cli.net.strategies import StartContext, Strategy
from twinfi_cli.net.transaction import Transaction
from twinfi_cli.services import watch
from twinfi_cli.state import HotspotState


def make_state(**changes: object) -> HotspotState:
    return support_state(**{"method": "fake", "sta_ssid_at_start": "Home", **changes})


class FakeStrategy(Strategy):
    keeps_wifi = True

    def __init__(self, name: str, reason: Optional[str] = None, error: Optional[str] = None):
        self.name = name
        self.description = f"fake {name}"
        self.reason = reason
        self.error = error
        self.rolled_back = False
        self.started = False

    def unavailable(self, ctx: StartContext) -> Optional[str]:
        return self.reason

    def start(self, ctx: StartContext, tx: Transaction) -> HotspotState:
        tx.on_rollback("undo", lambda: setattr(self, "rolled_back", True))
        if self.error:
            raise SetupError(self.error)
        self.started = True
        return make_state(method=self.name, channel=ctx.channel.number)

    def stop(self, state: HotspotState) -> None:
        pass


def stops_after(watcher: watch.Watcher, obs: watch.Observation) -> Callable[[HotspotState], watch.Observation]:
    """An ``observe`` that returns ``obs`` and asks ``watcher`` to stop."""

    def observe(_st: HotspotState) -> watch.Observation:
        watcher.stop_event.set()
        return obs

    return observe


def running() -> HotspotState:
    """The saved state of a hotspot the test expects to be up."""
    st = state_store.load()
    assert st is not None, "no hotspot is running"
    return st


CAP = HardwareCapability("wlo1", "phy0", True, True, True, True, 1)


IFACE = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", "Home")


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        as_root(self)
        self.out = mock.patch("sys.stdout").start()
        self.err = mock.patch("sys.stderr").start()
        self.addCleanup(mock.patch.stopall)
        mock.patch("twinfi_cli.hw.interfaces.client_interfaces", return_value=[IFACE]).start()
        mock.patch("twinfi_cli.hw.capability.probe", return_value=CAP).start()
        mock.patch("twinfi_cli.hw.interfaces.sta_link", return_value=StaLink("Home", 2437)).start()
        mock.patch("twinfi_cli.hw.interfaces.reg_country", return_value="IN").start()
        mock.patch("twinfi_cli.net.nm.scan", return_value="").start()
