"""Channel width and Wi-Fi generation: which settings to try, best first.

What a driver claims and what it accepts can differ, and hostapd may be built
without Wi-Fi 6. So this gives a short list to try in order. It always ends
with :data:`BASIC`, a 20 MHz channel with no optional features.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Callable, Iterable, List, Optional, Sequence, Tuple, TypeVar

from ..core import output
from ..core.errors import SetupError
from ..hw.bands import BandCapability
from .channels import Channel

T = TypeVar("T")

# The 5 GHz channels that together form each 80 MHz channel. Consecutive pairs form the 40 MHz ones.
_BLOCKS_80 = tuple(tuple(range(first, first + 16, 4)) for first in (36, 52, 100, 116, 132, 149))


@dataclass(frozen=True)
class RadioMode:
    width: int = 20  # MHz
    secondary: int = 0  # where the second 20 MHz of a wider channel is: 1 above, -1 below
    center: int = 0  # centre channel number of an 80 MHz channel
    short_gi: Tuple[int, ...] = ()  # channel widths to use the short guard interval on
    ax: bool = False  # Wi-Fi 6


BASIC = RadioMode()

# (method, driver) pairs where the faster settings have been tested on real hardware.
PROVEN = frozenset({("p2p", "iwlwifi")})


def go_fast(setting: str, method: str, driver: str) -> bool:
    """Does the ``width`` setting allow more than :data:`BASIC` here?"""
    return setting == "wide" or (setting == "auto" and (method, driver) in PROVEN)


def _widest(channel: Channel, cap: BandCapability, frequencies: Iterable[int]) -> RadioMode:
    """The widest channel around ``channel`` in which the card may transmit everywhere."""
    # 40 MHz on 2.4 GHz would cover most of the band and collide with the neighbours.
    block = next((b for b in _BLOCKS_80 if channel.band == "a" and channel.number in b), None)
    if block is None or not cap.ht40:
        return BASIC
    allowed = set(frequencies)

    def usable(numbers: Sequence[int]) -> bool:
        return all(Channel(n, "a").freq in allowed for n in numbers)

    index = block.index(channel.number)
    secondary = 1 if index % 2 == 0 else -1
    if cap.vht and usable(block):
        return RadioMode(width=80, secondary=secondary, center=block[0] + 6)
    if usable((channel.number, block[index + secondary])):
        return RadioMode(width=40, secondary=secondary)
    return BASIC


def modes(channel: Channel, cap: Optional[BandCapability], frequencies: Iterable[int]) -> List[RadioMode]:
    """Settings to try on ``channel``, best first; ``frequencies`` (MHz) are those an AP may use."""
    if cap is None:
        return [BASIC]
    widest = _widest(channel, cap, frequencies)
    best = replace(widest, short_gi=tuple(w for w in cap.short_gi if w <= widest.width))
    tries = []
    if cap.he and (best.width == 20 or cap.he80):
        tries.append(replace(best, ax=True))
    if best.width > 20:
        tries.append(best)
    return [*tries, BASIC]


def first_working(
    candidates: Sequence[RadioMode], attempt: Callable[[RadioMode], T], deadline: float = float("inf")
) -> Tuple[RadioMode, T]:
    """Run ``attempt`` with each mode until one doesn't raise :class:`SetupError`; the last error propagates.

    Once ``deadline`` (``time.monotonic``) has passed, only the last mode is tried.
    """
    for mode in candidates[:-1]:
        if time.monotonic() >= deadline:
            break
        try:
            return mode, attempt(mode)
        except SetupError as exc:
            output.dbg("Radio mode refused", width=mode.width, wifi6=mode.ax, reason=exc.message)
    return candidates[-1], attempt(candidates[-1])
