"""twinfi usage: what each device used, day by day, across hotspots."""

import csv
import io
import json
import os
import unittest
import unittest.mock as mock
from datetime import date
from typing import Callable, List, TypeVar

from tests.support import isolate_paths
from twinfi_cli import state as state_store
from twinfi_cli.cmd import usage as usage_cmd
from twinfi_cli.cmd.args import Args
from twinfi_cli.config import model, store
from twinfi_cli.core import paths
from twinfi_cli.core.errors import TwinfiError
from twinfi_cli.schema import HistoryFile, PendingHistory
from twinfi_cli.services import installation

T = TypeVar("T")
PHONE, LAPTOP = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"


class UsageCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        mock.patch.object(usage_cmd, "today", return_value=date(2026, 1, 20)).start()
        self.addCleanup(mock.patch.stopall)

    def run_cmd(self, **given: object) -> str:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(usage_cmd.cmd_usage(Args(**given)), 0)  # type: ignore[arg-type]
        return out.getvalue()

    def test_nothing_yet(self) -> None:
        self.assertIn("No data", self.run_cmd())
        self.assertEqual(json.loads(self.run_cmd(json=True)), {})

    def test_by_device(self) -> None:
        days = {
            "2026-01-20": {PHONE: 2_000_000},
            "2026-01-15": {PHONE: 1_000_000, LAPTOP: 50_000_000},
            "2026-01-01": {LAPTOP: 7_000_000},
        }
        state_store.save_history({"saves": 1, "days": days})
        config = model.normalize({})
        model.set_device_name(config, PHONE, "Mia's phone")
        store.save(config)
        out = self.run_cmd()
        lines = out.splitlines()
        laptop = next(line for line in lines if LAPTOP in line)
        self.assertIn("50 MB", laptop)  # 7 days
        self.assertIn("57 MB", laptop)  # 30 days
        phone = next(line for line in lines if PHONE in line)
        self.assertIn("Mia's phone", phone)
        self.assertIn("2 MB", phone)  # today
        self.assertLess(out.index(LAPTOP), out.index(PHONE))  # the most first
        self.assertIn("60 MB", out)  # all devices, 30 days
        self.assertEqual(json.loads(self.run_cmd(json=True))["2026-01-15"][LAPTOP], 50_000_000)

    def test_csv(self) -> None:
        """A row per day and device, oldest day first, for a spreadsheet."""
        self.assertEqual(self.run_cmd(csv=True), "date,device,mac,bytes\n")
        days = {"2026-01-20": {PHONE: 2_000_000}, "2026-01-15": {PHONE: 1, LAPTOP: 50_000_000}}
        state_store.save_history({"saves": 1, "days": days})
        config = model.normalize({})
        model.set_device_name(config, PHONE, 'Mia, "the" phone')
        store.save(config)
        self.assertEqual(
            list(csv.reader(io.StringIO(self.run_cmd(csv=True)))),
            [
                ["date", "device", "mac", "bytes"],
                ["2026-01-15", "", LAPTOP, "50000000"],
                ["2026-01-15", 'Mia, "the" phone', PHONE, "1"],
                ["2026-01-20", 'Mia, "the" phone', PHONE, "2000000"],
            ],
        )

    def test_reads_while_the_watcher_saves(self) -> None:
        noted: PendingHistory = {"saves": 2, "hotspot": None, "devices": {}, "days": {"2026-01-20": {PHONE: 1}}}
        state_store.save_pending_history(noted)
        state_store.save_history({"saves": 2, "days": {}})
        reads: List[str] = []

        def then_saved(read: Callable[[], T], name: str) -> Callable[[], T]:
            def reader() -> T:
                found = read()
                reads.append(name)
                if len(reads) == 1:  # the watcher saves between the two reads
                    state_store.save_history({"saves": 3, "days": {"2026-01-20": {PHONE: 1}}})
                    state_store.save_pending_history({"saves": 3, "hotspot": None, "devices": {}, "days": {}})
                return found

            return reader

        with (
            mock.patch.object(state_store, "load_history", then_saved(state_store.load_history, "history")),
            mock.patch.object(state_store, "load_pending_history", then_saved(state_store.load_pending_history, "p")),
        ):
            self.assertEqual(json.loads(self.run_cmd(json=True)), {"2026-01-20": {PHONE: 1}})

    def test_says_when_the_history_cant_be_read(self) -> None:
        with (
            mock.patch.object(state_store, "load_history", side_effect=PermissionError("denied")),
            self.assertRaisesRegex(TwinfiError, "Could not read the usage history"),
        ):
            usage_cmd.cmd_usage(Args())  # not "No data yet"

    def test_only_the_days_kept(self) -> None:
        state_store.save_history({"saves": 1, "days": {"2025-10-01": {PHONE: 1}, "2026-01-15": {PHONE: 2_000_000}}})
        self.assertEqual(json.loads(self.run_cmd(json=True)), {"2026-01-15": {PHONE: 2_000_000}})  # 90 days
        total = self.run_cmd().splitlines()[-1].split()
        self.assertEqual(total, ["All", "devices", "-", "2", "MB", "2", "MB"])  # nothing today

    def test_counts_not_saved_yet(self) -> None:
        state_store.save_history({"saves": 2, "days": {"2026-01-20": {PHONE: 1_000_000}}})
        noted: PendingHistory = {"saves": 2, "hotspot": None, "devices": {}, "days": {"2026-01-20": {PHONE: 2_000_000}}}
        state_store.save_pending_history(noted)  # the watcher's, since its last save
        self.assertIn("3 MB", self.run_cmd())
        self.assertEqual(json.loads(self.run_cmd(json=True)), {"2026-01-20": {PHONE: 3_000_000}})
        noted["saves"] = 1  # saved already: the watcher was stopped before it noted that
        state_store.save_pending_history(noted)
        self.assertEqual(json.loads(self.run_cmd(json=True)), {"2026-01-20": {PHONE: 1_000_000}})

    def test_an_unreadable_history_is_empty(self) -> None:
        paths.HISTORY.parent.mkdir(parents=True, exist_ok=True)
        empty: HistoryFile = {"saves": 0, "days": {}}
        for text in ("{not json", "[]", '{"saves": "x", "days": {}}', '{"saves": 1, "days": []}'):
            paths.HISTORY.write_text(text)
            self.assertEqual(state_store.load_history(), empty)
        paths.HISTORY.write_text(
            '{"saves": 1, "days": {"2026-01-01": {"x": "lots", "y": 2}, "2026-01-02": 3, "latest": {"y": 1}}}'
        )
        self.assertEqual(state_store.load_history(), {"saves": 1, "days": {"2026-01-01": {"y": 2}}})
        paths.HISTORY_PENDING.parent.mkdir(parents=True, exist_ok=True)
        paths.HISTORY_PENDING.write_text('{"saves": 1, "devices": {"x": 1}, "days": {"2026-01-01": {"y": 2}}}')
        self.assertEqual(state_store.load_pending_history()["days"], {"2026-01-01": {"y": 2}})
        paths.HISTORY_PENDING.write_text('{"saves": 1, "devices": [], "days": {}}')
        self.assertEqual(state_store.load_pending_history(), {"saves": 0, "hotspot": None, "devices": {}, "days": {}})

    def test_no_history_yet_has_had_no_saves(self) -> None:
        # Not one: a watcher's first pending days (saves 0) would be taken as saved already.
        self.assertEqual(state_store.load_history(), {"saves": 0, "days": {}})

    def test_true_is_no_count(self) -> None:
        # JSON's true is a Python int: a hand-edited file mustn't count it as 1.
        paths.HISTORY.parent.mkdir(parents=True, exist_ok=True)
        paths.HISTORY.write_text('{"saves": true, "days": {"2026-01-01": {"y": 2}}}')
        self.assertEqual(state_store.load_history(), {"saves": 0, "days": {}})
        paths.HISTORY.write_text('{"saves": 1, "days": {"2026-01-01": {"x": true, "y": 2}}}')
        self.assertEqual(state_store.load_history()["days"], {"2026-01-01": {"y": 2}})

    def test_reading_a_damaged_history_leaves_it_be(self) -> None:
        # `twinfi usage` only reads: only the watcher, saving over it, moves a damaged file aside.
        paths.HISTORY.parent.mkdir(parents=True, exist_ok=True)
        paths.HISTORY.write_text("{damaged")
        self.assertEqual(state_store.load_history(), {"saves": 0, "days": {}})
        self.assertEqual(paths.HISTORY.read_text(), "{damaged")
        self.assertEqual(list(paths.DATA_DIR.glob("history.json.corrupt-*")), [])

    def test_a_damaged_pending_record_is_nothing(self) -> None:
        paths.HISTORY_PENDING.parent.mkdir(parents=True, exist_ok=True)
        nothing: PendingHistory = {"saves": 0, "hotspot": None, "devices": {}, "days": {}}
        for saves in ('"x"', "true", "null"):
            paths.HISTORY_PENDING.write_text(f'{{"saves": {saves}, "hotspot": "A", "devices": {{}}, "days": {{}}}}')
            self.assertEqual(state_store.load_pending_history(), nothing, saves)
        # The parts that are wrong are left out, and the rest kept.
        paths.HISTORY_PENDING.write_text('{"saves": 2, "hotspot": 5, "devices": {}, "days": []}')
        self.assertEqual(state_store.load_pending_history(), {"saves": 2, "hotspot": None, "devices": {}, "days": {}})
        paths.HISTORY_PENDING.write_text('{"saves": 2, "hotspot": "A", "devices": {}, "days": {}}')
        self.assertEqual(state_store.load_pending_history()["hotspot"], "A")

    def test_anyone_can_read_the_history_whatever_the_umask(self) -> None:
        # `twinfi usage` reads them without root.
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        state_store.save_history({"saves": 1, "days": {}})
        state_store.save_pending_history({"saves": 1, "hotspot": None, "devices": {}, "days": {}})
        self.assertEqual(paths.DATA_DIR.stat().st_mode & 0o777, 0o755)
        self.assertEqual(paths.HISTORY.stat().st_mode & 0o777, 0o644)
        self.assertEqual(paths.HISTORY_PENDING.stat().st_mode & 0o777, 0o644)
        self.assertEqual(paths.RUN_DIR.stat().st_mode & 0o777, 0o755)  # and the directory it's in

    def test_uninstall_removes_it_unless_settings_are_kept(self) -> None:
        # A stand-in for the sleep hook: the real one is there where twinfi is installed.
        paths.RUN_DIR.parent.mkdir(parents=True, exist_ok=True)
        hook = paths.RUN_DIR.parent / "twinfi-sleep"
        hook.touch()
        mock.patch.object(installation, "EXTRA_FILES", (hook,)).start()
        state_store.save_history({"saves": 1, "days": {"2026-01-20": {PHONE: 1}}})
        installation.remove_leftovers(keep_config=True)
        self.assertFalse(hook.exists())
        self.assertTrue(paths.HISTORY.exists())
        installation.remove_leftovers(keep_config=False)
        self.assertFalse(paths.DATA_DIR.exists())
