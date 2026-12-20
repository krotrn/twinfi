"""Counting the data each device used, across reconnects (data_cap and status)."""

import unittest
from typing import Optional

from twinfi_cli.net import usage
from twinfi_cli.net.clients import StationStats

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
