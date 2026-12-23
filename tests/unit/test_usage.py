"""Counting the data each device used, across reconnects (data_cap and status)."""

import unittest
from datetime import date, timedelta
from typing import Optional

from twinfi_cli.net import usage
from twinfi_cli.net.clients import StationStats
from twinfi_cli.schema import HistoryFile, PendingHistory

PHONE, LAPTOP = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"


def radio(down: Optional[int], up: Optional[int] = 0, seconds: Optional[int] = None) -> StationStats:
    return StationStats(download_bytes=down, upload_bytes=up, connected_seconds=seconds)


class TallyTests(unittest.TestCase):
    def test_counts_both_ways(self) -> None:
        records: usage.Usage = {}
        self.assertTrue(usage.tally(records, {PHONE: radio(300, 200)}))
        self.assertEqual(usage.by_device(records), {PHONE: 500})
        self.assertFalse(usage.tally(records, {PHONE: radio(300, 200)}))  # nothing new

    def test_a_connection_grows(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(100, seconds=10)})
        usage.tally(records, {PHONE: radio(900, seconds=40)})
        self.assertEqual(usage.by_device(records), {PHONE: 900})

    def test_a_counter_that_went_back_is_a_new_connection(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(900)})
        usage.tally(records, {PHONE: radio(50)})
        self.assertEqual(usage.by_device(records), {PHONE: 950})

    def test_a_shorter_connection_is_a_new_one_even_with_more_bytes(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(100, seconds=600)})
        usage.tally(records, {PHONE: radio(400, seconds=20)})  # reconnected and used 400 since
        self.assertEqual(usage.by_device(records), {PHONE: 500})

    def test_devices_that_left_keep_their_count(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(100), LAPTOP: radio(7)})
        usage.tally(records, {LAPTOP: radio(9)})
        self.assertEqual(usage.by_device(records), {PHONE: 100, LAPTOP: 9})

    def test_drivers_without_counters_are_skipped(self) -> None:
        records: usage.Usage = {}
        self.assertFalse(usage.tally(records, {PHONE: radio(None), LAPTOP: radio(5, None)}))
        self.assertEqual(records, {})

    def test_a_device_without_counters_doesnt_hold_back_the_others(self) -> None:
        records: usage.Usage = {}
        self.assertTrue(usage.tally(records, {PHONE: radio(None), LAPTOP: radio(5)}))
        self.assertEqual(usage.by_device(records), {LAPTOP: 5})

    def test_a_connection_read_twice_in_the_same_second_is_the_same_one(self) -> None:
        # The radio's connected time is in whole seconds: two looks a moment apart can read the
        # same, and that is no reconnect (counting it as one would count the first bytes twice).
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(100, seconds=30)})
        usage.tally(records, {PHONE: radio(150, seconds=30)})
        self.assertEqual(usage.by_device(records), {PHONE: 150})

    def test_a_connected_time_that_comes_and_goes(self) -> None:
        # Some drivers leave the connected time out of some readings: the byte counter decides then.
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(100, seconds=None)})
        usage.tally(records, {PHONE: radio(200, seconds=40)})
        usage.tally(records, {PHONE: radio(300, seconds=None)})
        self.assertEqual(usage.by_device(records), {PHONE: 300})


class OverCapTests(unittest.TestCase):
    def test_at_or_past_the_cap(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(2_000_000), LAPTOP: radio(999_999)})
        self.assertEqual(usage.over_cap(records, 1), {PHONE})
        self.assertEqual(usage.over_cap(records, 2), {PHONE})
        self.assertEqual(usage.over_cap(records, 3), set())

    def test_counts_from_the_days_baseline(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(3_000_000), LAPTOP: radio(1_000_000)})
        base = {PHONE: 2_500_000}  # what the phone had used when the day began
        self.assertEqual(usage.over_cap(records, 1, base), {LAPTOP})
        self.assertEqual(usage.since(records, base), {PHONE: 500_000, LAPTOP: 1_000_000})
        self.assertEqual(usage.since(records, {PHONE: 9_000_000}), {PHONE: 0, LAPTOP: 1_000_000})

    def test_a_devices_own_cap_comes_first(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(600_000), LAPTOP: radio(5_000_000)})
        self.assertEqual(usage.over_cap(records, 2, None, {PHONE: 1, LAPTOP: 0}), set())
        self.assertEqual(usage.over_cap(records, 2, None, {}), {LAPTOP})
        self.assertEqual(usage.over_cap(records, None, None, {PHONE: 1}), set())
        self.assertEqual(usage.over_cap(records, None, None, {LAPTOP: 3}), {LAPTOP})
        self.assertEqual(usage.over_cap(records, 1, {LAPTOP: 4_500_000}, {LAPTOP: 1}), set())

    def test_no_cap(self) -> None:
        records: usage.Usage = {}
        usage.tally(records, {PHONE: radio(10**12)})
        self.assertEqual(usage.over_cap(records, None), set())

    def test_how_long_a_device_stays_slowed(self) -> None:
        self.assertEqual(usage.slowed_until("daily"), "until midnight")
        self.assertEqual(usage.slowed_until("session"), "until the hotspot stops")


def pending(saves: int = 0, days: Optional[usage.History] = None) -> PendingHistory:
    return {"saves": saves, "hotspot": "A", "devices": {}, "days": days or {}}


class HistoryTests(unittest.TestCase):
    def test_notes_what_each_device_used_each_day(self) -> None:
        noted = pending()
        self.assertTrue(usage.note(noted, "A", {PHONE: radio(500)}, date(2026, 1, 1)))
        usage.note(noted, "A", {PHONE: radio(800), LAPTOP: radio(7)}, date(2026, 1, 1))
        usage.note(noted, "A", {PHONE: radio(100)}, date(2026, 1, 2))  # reconnected
        self.assertFalse(usage.note(noted, "A", {PHONE: radio(100)}, date(2026, 1, 2)))
        self.assertEqual(noted["days"], {"2026-01-01": {PHONE: 800, LAPTOP: 7}, "2026-01-02": {PHONE: 100}})

    def test_every_byte_counts_and_nothing_notes_an_empty_day(self) -> None:
        noted = pending()
        usage.note(noted, "A", {PHONE: radio(10)}, date(2026, 1, 1))
        usage.note(noted, "A", {PHONE: radio(10)}, date(2026, 1, 2))  # nothing new: no record that day
        usage.note(noted, "A", {PHONE: radio(11)}, date(2026, 1, 3))
        self.assertEqual(noted["days"], {"2026-01-01": {PHONE: 10}, "2026-01-03": {PHONE: 1}})

    def test_a_new_hotspot_means_new_connections(self) -> None:
        noted = pending()
        usage.note(noted, "A", {PHONE: radio(200)}, date(2026, 1, 1))
        usage.note(noted, "B", {PHONE: radio(300)}, date(2026, 1, 1))  # more than before, but from 0 again
        self.assertEqual(noted["days"], {"2026-01-01": {PHONE: 500}})
        self.assertEqual(noted["hotspot"], "B")

    def test_folds_pending_days_in_once(self) -> None:
        history: HistoryFile = {"saves": 3, "days": {"2026-01-01": {PHONE: 5}}}
        noted = pending(3, {"2026-01-01": {PHONE: 1}, "2026-01-02": {LAPTOP: 2}})
        usage.fold(history, noted, date(2026, 1, 2))
        self.assertEqual(history, {"saves": 4, "days": {"2026-01-01": {PHONE: 6}, "2026-01-02": {LAPTOP: 2}}})
        usage.settle(history, noted)  # saved, but not yet marked as such: a new watcher's first look
        self.assertEqual((noted["saves"], noted["days"]), (4, {}))
        noted["days"], history["saves"] = {"2026-01-03": {PHONE: 1}}, 7  # the history was put back by hand
        usage.fold(history, noted, date(2026, 1, 3))
        self.assertEqual((history["saves"], history["days"]["2026-01-03"]), (8, {PHONE: 1}))  # kept all the same

    def test_folding_forgets_the_oldest_days(self) -> None:
        today = date(2026, 6, 1)
        oldest = (today - timedelta(days=usage.HISTORY_DAYS - 1)).isoformat()  # 90 days with today
        too_old = (today - timedelta(days=usage.HISTORY_DAYS)).isoformat()
        history: HistoryFile = {"saves": 0, "days": {"2025-01-01": {PHONE: 5}, too_old: {PHONE: 6}, oldest: {PHONE: 7}}}
        usage.fold(history, pending(0, {"2026-06-01": {PHONE: 1}}), today)
        self.assertEqual(sorted(history["days"]), [oldest, "2026-06-01"])  # the file doesn't grow forever

    def test_settles_a_pending_record_already_saved(self) -> None:
        history: HistoryFile = {"saves": 4, "days": {}}
        noted = pending(3, {"2026-01-01": {PHONE: 1}})
        usage.settle(history, noted)
        self.assertEqual((noted["saves"], noted["days"]), (4, {}))
        noted = pending(4, {"2026-01-01": {PHONE: 1}})  # counted since that save: not in the history yet
        usage.settle(history, noted)
        self.assertEqual(noted["days"], {"2026-01-01": {PHONE: 1}})
        noted = pending(9, {"2026-01-01": {PHONE: 1}})  # the history went (removed by hand): keep the days
        usage.settle(history, noted)
        self.assertEqual(noted["days"], {"2026-01-01": {PHONE: 1}})
        usage.fold(history, noted, date(2026, 1, 1))
        self.assertEqual(history, {"saves": 10, "days": {"2026-01-01": {PHONE: 1}}})

    def test_days_add_up_and_old_ones_go(self) -> None:
        history: usage.History = {}
        usage.add_history(history, date(2026, 1, 1), {PHONE: 100})
        usage.add_history(history, date(2026, 1, 1), {PHONE: 50, LAPTOP: 5})
        usage.add_history(history, date(2026, 1, 20), {PHONE: 1})
        self.assertEqual(history["2026-01-01"], {PHONE: 150, LAPTOP: 5})
        self.assertEqual(usage.history_totals(history, date(2026, 1, 20), 1), {PHONE: 1})
        self.assertEqual(usage.history_totals(history, date(2026, 1, 20), 20), {PHONE: 151, LAPTOP: 5})
        self.assertEqual(usage.history_totals(history, date(2026, 1, 20), 19), {PHONE: 1})
        usage.merge(history, {"2026-01-20": {PHONE: 2}, "2026-01-21": {LAPTOP: 3}})
        self.assertEqual((history["2026-01-20"], history["2026-01-21"]), ({PHONE: 3}, {LAPTOP: 3}))
        del history["2026-01-21"]
        usage.prune(history, date(2026, 1, 20) + timedelta(days=usage.HISTORY_DAYS - 1))  # 90 days kept
        self.assertEqual(list(history), ["2026-01-20"])
