import sys
import types
import unittest
import unittest.mock as mock
from types import SimpleNamespace
from typing import Optional, TextIO

from tests.support import as_root, isolate_paths
from twinfi_cli import share, state
from twinfi_cli.cmd import qr
from twinfi_cli.cmd.args import Args
from twinfi_cli.config import model, store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import TwinfiError


class ShareStringTests(unittest.TestCase):
    def test_escapes_and_hidden(self) -> None:
        self.assertEqual(share.wifi_share_string("My;Net", 'pa:ss,"w'), r"WIFI:T:WPA;S:My\;Net;P:pa\:ss\,\"w;;")
        self.assertEqual(share.wifi_share_string("N", "p", hidden=True), "WIFI:T:WPA;S:N;P:p;H:true;;")
        self.assertEqual(share.wifi_share_string("a\\b", "p"), r"WIFI:T:WPA;S:a\\b;P:p;;")
        self.assertEqual(share.wifi_share_string("", "x"), "")
        self.assertEqual(share.wifi_share_string("N", ""), "")


def fake_qrcode() -> types.ModuleType:
    module = types.ModuleType("qrcode")

    class QRCode:
        def __init__(self, **kw: object) -> None:
            self.data: Optional[str] = None

        def add_data(self, data: str) -> None:
            self.data = data

        def make(self, fit: bool) -> None:
            pass

        def print_ascii(self, out: TextIO, invert: bool) -> None:
            out.write(f"<QR {self.data}>\n")

    vars(module).update(constants=SimpleNamespace(ERROR_CORRECT_M=0), QRCode=QRCode)
    return module


class QrCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        as_root(self)
        self.out = mock.patch("sys.stdout").start()
        mock.patch("sys.stderr").start()
        self.addCleanup(mock.patch.stopall)

    def written(self) -> str:
        return "".join(str(c.args[0]) for c in self.out.write.call_args_list)

    def save(self, **settings: str) -> None:
        config = store.load()
        for key, value in settings.items():
            model.set_field(config, key, value)
        store.save(config)

    def test_prints_qr_with_hidden_flag(self) -> None:
        self.save(ssid="Cafe", password="secret123", hidden="yes")
        with mock.patch.dict(sys.modules, {"qrcode": fake_qrcode()}):
            self.assertEqual(qr.cmd_qr(Args()), 0)
        self.assertIn("<QR WIFI:T:WPA;S:Cafe;P:secret123;H:true;;>", self.written())
        self.assertIn("(hidden)", self.written())

    def test_without_qrcode_module_prints_the_payload(self) -> None:
        self.save(password="secret123")
        with mock.patch.dict(sys.modules, {"qrcode": None}):
            self.assertIsNone(share.qr_text("x"))
            self.assertIsNone(share.qr_matrix("x"))
            self.assertEqual(qr.cmd_qr(Args()), 0)
        self.assertIn("QR payload: WIFI:T:WPA;", self.written())

    def test_shows_the_running_network_not_unapplied_changes(self) -> None:
        self.save(ssid="Cafe", password="newpass123")
        state.save_join("Cafe", "oldpass123", False)
        self.assertEqual(paths.JOIN_PATH.stat().st_mode & 0o777, 0o600)
        with mock.patch("twinfi_cli.services.lifecycle.current", return_value=object()):
            with mock.patch.dict(sys.modules, {"qrcode": fake_qrcode()}):
                self.assertEqual(qr.cmd_qr(Args()), 0)
        self.assertIn("P:oldpass123;", self.written())
        self.assertNotIn("newpass123", self.written())
        # Once the hotspot is down, the saved settings are what the next start uses.
        state.clear()
        self.assertFalse(paths.JOIN_PATH.exists())
        with mock.patch.dict(sys.modules, {"qrcode": fake_qrcode()}):
            qr.cmd_qr(Args())
        self.assertIn("P:newpass123;", self.written())

    def test_no_password_yet(self) -> None:
        with self.assertRaises(TwinfiError):
            qr.cmd_qr(Args())


if __name__ == "__main__":
    unittest.main()
