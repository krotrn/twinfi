"""usage: what each device used, day by day, across hotspots (the watcher keeps the count)."""

from __future__ import annotations

import csv
import json
import sys
from datetime import date
from typing import Dict, List, Mapping, Tuple

from .. import state as state_store
from .. import units
from ..config import store
from ..core.errors import TwinfiError
from ..net import usage
from .args import Args

PERIODS: Tuple[Tuple[str, int], ...] = (("TODAY", 1), ("7 DAYS", 7), ("30 DAYS", 30))


def today() -> date:
    return date.today()


def cmd_usage(args: Args) -> int:
    # The notes first: if the watcher saves in between, the history read next has their days.
    pending = state_store.load_pending_history()
    try:
        saved = state_store.load_history()
    except OSError as exc:
        raise TwinfiError(f"Could not read the usage history: {exc}") from exc
    usage.settle(saved, pending)  # the pending days not saved yet: what the watcher counted since
    history = saved["days"]
    usage.merge(history, pending["days"])
    usage.prune(history, today())
    if args.json:
        print(json.dumps(history, indent=2, sort_keys=True))
        return 0
    names = store.load()["device_names"]
    if args.csv:
        _write_csv(history, names)
        return 0
    day = today()
    totals = [usage.history_totals(history, day, days) for _, days in PERIODS]
    macs = sorted(set().union(*totals), key=lambda mac: (-totals[-1].get(mac, 0), mac))
    if not macs:
        print("No data yet: the hotspot's watcher counts what devices use while the hotspot runs.")
        return 0
    print(f"{'DEVICE':<20} {'MAC':<18} " + " ".join(f"{label:>9}" for label, _ in PERIODS))
    for mac in macs:
        print(f"{names.get(mac, '-')[:20]:<20} {mac:<18} " + _sizes(totals, mac))
    print(f"{'All devices':<20} {'':<18} " + " ".join(f"{_size(sum(t.values())) or '-':>9}" for t in totals))
    return 0


def _write_csv(history: usage.History, names: Mapping[str, str]) -> None:
    """A row per day and device, the oldest day first."""
    rows = csv.writer(sys.stdout, lineterminator="\n")
    rows.writerow(("date", "device", "mac", "bytes"))
    for day, record in sorted(history.items()):
        rows.writerows((day, names.get(mac, ""), mac, count) for mac, count in sorted(record.items()))


def _sizes(totals: List[Dict[str, int]], mac: str) -> str:
    return " ".join(f"{_size(t.get(mac, 0)) or '-':>9}" for t in totals)


def _size(count: int) -> str:
    """A whole number of units without ".0": "50 MB" rather than "50.0 MB"."""
    return units.data_size(count).replace(".0 ", " ") if count else ""
