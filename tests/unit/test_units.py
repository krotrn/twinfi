import unittest
from datetime import datetime, timedelta, timezone

from twinfi_cli import units


class UnitsTests(unittest.TestCase):
    def test_data_size_in_decimal_units(self) -> None:
        cases = {0: "0 B", 999: "999 B", 1000: "1.0 kB", 15300: "15.3 kB", 123456: "123 kB", 1_234_567_890: "1.2 GB"}
        for count, text in cases.items():
            with self.subTest(count):
                self.assertEqual(units.data_size(count), text)
        self.assertEqual(units.data_size(5 * 10**15), "5000 TB")  # no unit above TB
        self.assertEqual(units.data_size(None), "")

    def test_megabytes_without_a_needless_decimal(self) -> None:
        cases = {500: "500 MB", 2000: "2 GB", 1500: "1.5 GB", 1_000_000: "1 TB"}
        for mb, text in cases.items():
            with self.subTest(mb):
                self.assertEqual(units.megabytes(mb), text)
        self.assertEqual(units.megabytes(None), "")

    def test_duration_rounds_down(self) -> None:
        cases = {5: "5 s", 60: "1 min", 1502: "25 min", 3600: "1 h", 11100: "3 h 5 min", 90000: "1 d 1 h"}
        for seconds, text in cases.items():
            with self.subTest(seconds):
                self.assertEqual(units.duration(seconds), text)
        self.assertEqual(units.duration(2 * 86400), "2 d")
        self.assertEqual(units.duration(None), "")

    def test_clock_is_local_time(self) -> None:
        when = "2026-01-02T10:30:00+00:00"
        self.assertEqual(units.clock(when), datetime.fromisoformat(when).astimezone().strftime("%H:%M"))
        for nothing in (None, "", "later"):
            self.assertEqual(units.clock(nothing), "")

    def test_moment_names_another_day(self) -> None:
        soon = (datetime.now(timezone.utc) + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if soon.astimezone().date() == datetime.now().astimezone().date():  # not just before midnight
            self.assertEqual(units.moment(soon.isoformat()), units.clock(soon.isoformat()))
        later = soon + timedelta(days=3)
        self.assertEqual(units.moment(later.isoformat()), later.astimezone().strftime("%a %d %b %H:%M"))
        for nothing in (None, "", "later"):  # like clock(): no time, no text
            self.assertEqual(units.moment(nothing), "")

    def test_signal_quality(self) -> None:
        self.assertEqual(units.signal_quality(-40), "good")
        self.assertEqual(units.signal_quality(units.GOOD_SIGNAL_DBM), "good")
        self.assertEqual(units.signal_quality(units.GOOD_SIGNAL_DBM - 1), "fair")
        self.assertEqual(units.signal_quality(units.FAIR_SIGNAL_DBM - 1), "weak")
        self.assertEqual(units.signal_quality(None), "")


if __name__ == "__main__":
    unittest.main()
