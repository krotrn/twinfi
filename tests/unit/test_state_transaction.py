import unittest
import unittest.mock as mock
from typing import List

from tests.support import isolate_paths
from tests.support import make_state as sample
from twinfi_cli import state
from twinfi_cli.core import paths
from twinfi_cli.net.transaction import Transaction


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_round_trip(self) -> None:
        st = sample(client_limits={"aa:bb:cc:dd:ee:ff": {"pref": 49152, "kbps": 100}})
        state.save(st)
        self.assertEqual(state.load(), st)
        self.assertEqual(oct(paths.STATE_PATH.stat().st_mode & 0o777), "0o644")
        state.clear()
        self.assertIsNone(state.load())

    def test_unknown_keys_ignored_and_corrupt_is_none(self) -> None:
        state.save(sample())
        paths.STATE_PATH.write_text(paths.STATE_PATH.read_text().replace('"method"', '"future_key": 1, "method"'))
        loaded = state.load()
        self.assertEqual(loaded.method if loaded else None, "hostapd")
        paths.STATE_PATH.write_text("{")
        self.assertIsNone(state.load())
        paths.STATE_PATH.write_text("{}")
        self.assertIsNone(state.load())

    def test_interface_exists(self) -> None:
        self.assertFalse(state.interface_exists("wlo1"))
        self.assertFalse(state.interface_exists(None))
        (paths.SYSFS_NET / "wlo1").mkdir()
        self.assertTrue(state.interface_exists("wlo1"))


class TransactionTests(unittest.TestCase):
    def test_rollback_in_reverse_on_error(self) -> None:
        order: List[str] = []

        def failing_setup() -> None:
            with Transaction() as tx:
                tx.on_rollback("a", lambda: order.append("a"))
                tx.on_rollback("b", lambda: order.append("b"))
                raise RuntimeError("boom")

        self.assertRaises(RuntimeError, failing_setup)
        self.assertEqual(order, ["b", "a"])

    def test_commit_keeps_changes(self) -> None:
        undo = mock.Mock()
        with Transaction() as tx:
            tx.on_rollback("a", undo)
            tx.commit()
        undo.assert_not_called()

    def test_missing_commit_rolls_back(self) -> None:
        undo = mock.Mock()
        with Transaction() as tx:
            tx.on_rollback("a", undo)
        undo.assert_called_once()

    def test_failing_undo_does_not_stop_others(self) -> None:
        later = mock.Mock()
        with self.assertLogs("twinfi_cli.net.transaction", "WARNING") as logs:
            with Transaction() as tx:
                tx.on_rollback("first", later)
                tx.on_rollback("broken", mock.Mock(side_effect=OSError("x")))
        later.assert_called_once()
        self.assertIn("Cleanup step 'broken' failed: x", logs.output[0])


if __name__ == "__main__":
    unittest.main()
