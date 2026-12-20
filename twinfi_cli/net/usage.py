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

from typing import Dict, Mapping, Optional, Set

from ..schema import UsageRecord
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


def slowed_until(period: str) -> str:
    """How long a device past the data_cap stays slowed, with data_cap_period ``period``."""
    return "until midnight" if period == "daily" else "until the hotspot stops"
