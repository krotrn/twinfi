"""How twinfi words quantities: data sizes, durations, signal strength and times.

Pure functions, used by the CLI and the app alike so both say the same thing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

_SIZES = ("B", "kB", "MB", "GB", "TB")

# Received signal, in dBm, from which a link counts as good or fair. Below "fair"
# devices drop to slow rates and lose packets.
GOOD_SIGNAL_DBM = -60
FAIR_SIGNAL_DBM = -70


def data_size(count: Optional[int]) -> str:
    """``count`` bytes in decimal units, the way phones and file managers show data: "1.2 GB"."""
    if count is None:
        return ""
    value, unit = float(count), _SIZES[0]
    for bigger in _SIZES[1:]:
        if value < 1000:
            break
        value, unit = value / 1000, bigger
    return f"{value:.0f} {unit}" if unit == "B" or value >= 100 else f"{value:.1f} {unit}"


def megabytes(mb: Optional[int]) -> str:
    """A size given in MB, such as the data_cap setting, the same way but without a needless ".0": "2 GB"."""
    return data_size(mb * 1_000_000).replace(".0 ", " ") if mb is not None else ""


def duration(seconds: Optional[int]) -> str:
    """A short, rounded-down duration: "40 s", "25 min", "3 h 5 min", "2 d 4 h"."""
    if seconds is None:
        return ""
    minutes, hours = seconds // 60, seconds // 3600
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{minutes} min"
    if seconds < 86400:
        rest = minutes % 60
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    rest = hours % 24
    return f"{hours // 24} d {rest} h" if rest else f"{hours // 24} d"


def signal_quality(dbm: Optional[int]) -> str:
    """ "good", "fair" or "weak" for a received signal strength; "" if unknown."""
    if dbm is None:
        return ""
    if dbm >= GOOD_SIGNAL_DBM:
        return "good"
    return "fair" if dbm >= FAIR_SIGNAL_DBM else "weak"


def moment(iso: Optional[str]) -> str:
    """Like :func:`clock`, with the day when it isn't today ("Sat 03 Jan 14:32")."""
    try:
        when = datetime.fromisoformat(iso).astimezone() if iso else None
    except ValueError:
        return ""
    if when is None:
        return ""
    return when.strftime("%H:%M" if when.date() == datetime.now().astimezone().date() else "%a %d %b %H:%M")


def clock(iso: Optional[str]) -> str:
    """An ISO 8601 time as this computer's hours and minutes ("14:32"); "" if it isn't one."""
    try:
        when = datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return ""
    return when.astimezone().strftime("%H:%M") if when else ""
