"""Data each device used since the hotspot started, counted across reconnects.

The radio counts a device's bytes per connection: when the device reconnects,
its counters start again at 0. The watcher reads them every so often and
:func:`tally` adds each finished connection to the device's record, so the
records (``paths.USAGE``) hold what every device used, connected or not, until
the hotspot stops. The data_cap setting is enforced from them.
"""

from __future__ import annotations

from typing import Dict, Mapping, Optional, Set

from ..schema import UsageRecord
from .clients import StationStats

Usage = Dict[str, UsageRecord]  # MAC -> its record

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


def over_cap(usage: Mapping[str, UsageRecord], cap_mb: Optional[int]) -> Set[str]:
    """The devices that used ``cap_mb`` or more; none without a cap."""
    if not cap_mb:
        return set()
    return {mac for mac, used in by_device(usage).items() if used >= cap_mb * MB}
