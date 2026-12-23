"""Data each device used since the hotspot started, counted across reconnects.

The radio counts a device's bytes per connection: when the device reconnects,
its counters start again at 0. The watcher reads them every so often and
:func:`tally` adds each finished connection to the device's record, so the
records (``paths.USAGE``) hold what every device used, connected or not, until
the hotspot stops. The data_cap setting is enforced from them: from the start,
or with data_cap_period=daily :func:`since` the day's ``base``, what each
device had used when the day began.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, Mapping, Optional, Set

from ..schema import HistoryFile, PendingHistory, UsageRecord
from .clients import StationStats

Usage = Dict[str, UsageRecord]  # MAC -> its record
Base = Dict[str, int]  # MAC -> bytes it had used when the day began (data_cap_period=daily)

MB = 1_000_000


def _reconnected(record: UsageRecord, count: int, seconds: Optional[int]) -> bool:
    """Is ``count`` from a new connection? Its counter went back, or it has been up for less time."""
    if count < record["last"]:
        return True
    return seconds is not None and record["seconds"] is not None and seconds < record["seconds"]


def tally(usage: Usage, stations: Mapping[str, StationStats]) -> bool:
    """Add the radio's counters (``stations``, the connected devices) to ``usage``; True if it changed."""
    changed = False
    for mac, stats in stations.items():
        count = stats.both_ways()
        if count is None:
            continue
        old = usage.get(mac)
        if old is None:
            record: UsageRecord = {"counted": 0, "last": count, "seconds": stats.connected_seconds}
        else:
            counted = (
                old["counted"] + old["last"] if _reconnected(old, count, stats.connected_seconds) else old["counted"]
            )
            record = {"counted": counted, "last": count, "seconds": stats.connected_seconds}
        if record != old:
            usage[mac] = record
            changed = True
    return changed


def by_device(usage: Mapping[str, UsageRecord]) -> Dict[str, int]:
    """MAC -> bytes it used since the hotspot started."""
    return {mac: record["counted"] + record["last"] for mac, record in usage.items()}


def since(usage: Mapping[str, UsageRecord], base: Mapping[str, int]) -> Dict[str, int]:
    """MAC -> bytes it used since it had used ``base[mac]`` (none: since the start)."""
    return {mac: max(used - base.get(mac, 0), 0) for mac, used in by_device(usage).items()}


def over_cap(
    usage: Mapping[str, UsageRecord],
    cap_mb: Optional[int],
    base: Optional[Mapping[str, int]] = None,
    caps: Optional[Mapping[str, int]] = None,
) -> Set[str]:
    """The devices that used their cap or more, since the start or since ``base``. A device's
    cap is its own in ``caps`` (MB; 0: none), else ``cap_mb`` (None: none)."""
    own = caps or {}
    over = set()
    for mac, used in since(usage, base or {}).items():
        cap = own.get(mac, cap_mb)
        if cap and used >= cap * MB:
            over.add(mac)
    return over


def total(usage: Mapping[str, UsageRecord], base: Optional[Mapping[str, int]] = None) -> int:
    """Bytes all devices used together, since the start or since ``base``."""
    return sum(since(usage, base or {}).values())


def slowed_until(period: str) -> str:
    """How long a device past the data_cap stays slowed, with data_cap_period ``period``."""
    return "until midnight" if period == "daily" else "until the hotspot stops"


# ── history: what each device used, day by day, across hotspots ───────────────
#
# Each count goes to a PendingHistory, cheap to write (in /run), with its own
# record of the radio's counters, so a restarted watcher carries on where the
# last one stopped. Every few minutes the pending days are folded into the
# HistoryFile on disk. Both carry the number of saves: pending days counted
# before the last save are in the history already, and aren't added again.

History = Dict[str, Dict[str, int]]  # local date (YYYY-MM-DD) -> MAC -> bytes that day
HISTORY_DAYS = 90  # days kept


def note(pending: PendingHistory, hotspot: str, stations: Mapping[str, StationStats], day: date) -> bool:
    """Add what the devices connected to ``hotspot`` (its started_at) used since the last look to
    ``day``; True if ``pending`` changed. Another hotspot's devices connected again, from 0.
    After a gap (no watcher for a while), what the gap used goes to ``day``: when isn't known."""
    if pending["hotspot"] != hotspot:
        pending["hotspot"], pending["devices"] = hotspot, {}
    before = by_device(pending["devices"])
    changed = tally(pending["devices"], stations)
    grown = {mac: used - before.get(mac, 0) for mac, used in by_device(pending["devices"]).items()}
    add_history(pending["days"], day, {mac: used for mac, used in grown.items() if used > 0})
    return changed


def settle(history: HistoryFile, pending: PendingHistory) -> None:
    """Forget pending days that a save already put in ``history`` (the watcher stopped before noting it)."""
    if pending["saves"] < history["saves"]:
        pending["saves"], pending["days"] = history["saves"], {}


def fold(history: HistoryFile, pending: PendingHistory, today: date) -> None:
    """Add the pending days (settled when first read) to ``history`` and forget the oldest.
    The caller saves it, then empties ``pending``'s days and gives it ``history``'s saves."""
    merge(history["days"], pending["days"])
    prune(history["days"], today)
    history["saves"] = max(history["saves"], pending["saves"]) + 1


def add_history(history: History, day: date, used: Mapping[str, int]) -> None:
    """Add ``used`` (MAC -> bytes) to ``day``'s record."""
    if used:
        merge(history, {day.isoformat(): used})


def merge(history: History, more: Mapping[str, Mapping[str, int]]) -> None:
    """Add every day of ``more`` to ``history``."""
    for day, used in more.items():
        record = history.setdefault(day, {})
        for mac, count in used.items():
            record[mac] = record.get(mac, 0) + count


def prune(history: History, today: date, keep: int = HISTORY_DAYS) -> None:
    """Forget the days more than ``keep`` days before ``today``."""
    oldest = (today - timedelta(days=keep - 1)).isoformat()
    for day in [day for day in history if day < oldest]:
        del history[day]


def history_totals(history: Mapping[str, Mapping[str, int]], today: date, days: int) -> Dict[str, int]:
    """MAC -> bytes in the ``days`` days up to ``today``, today included."""
    first = (today - timedelta(days=days - 1)).isoformat()
    totals: Dict[str, int] = {}
    for day, record in history.items():
        if first <= day <= today.isoformat():
            for mac, count in record.items():
                totals[mac] = totals.get(mac, 0) + count
    return totals
