"""Ways of bringing a hotspot up, tried in order of preference.

Each strategy:

* says up front whether it can run (``unavailable`` returns a reason or None);
* builds the hotspot inside a :class:`Transaction`, so a failure part-way
  leaves nothing behind;
* returns a :class:`HotspotState` holding everything ``stop`` needs.

One module per strategy (``hostapd_ap``, ``p2p_group``, ``nm_hotspot``), on
:mod:`.base` and :mod:`.sharing`; this package is their public interface and
registry. To add a strategy, subclass :class:`Strategy` in a module of its
own, implement the three methods and register it in ``STRATEGIES`` below.
"""

from __future__ import annotations

from typing import Dict, List

from ...core.errors import UsageError
from ...state import HotspotState
from .base import StartContext, Strategy
from .hostapd_ap import HostapdStrategy
from .nm_hotspot import NmSingleStrategy, NmVirtualStrategy
from .p2p_group import P2pStrategy

__all__ = [
    "BY_NAME",
    "STRATEGIES",
    "HostapdStrategy",
    "NmSingleStrategy",
    "NmVirtualStrategy",
    "P2pStrategy",
    "StartContext",
    "Strategy",
    "candidates",
    "for_state",
]

STRATEGIES: List[Strategy] = [HostapdStrategy(), NmVirtualStrategy(), P2pStrategy(), NmSingleStrategy()]
BY_NAME: Dict[str, Strategy] = {s.name: s for s in STRATEGIES}
# Names used in state/CLI by apsta <= 0.6.
BY_NAME["nmcli-force"] = BY_NAME["nmcli-single"]


def for_state(state: HotspotState) -> Strategy:
    return BY_NAME.get(state.method, BY_NAME["nmcli-single"])


def candidates(method: str) -> List[Strategy]:
    if method in ("", "auto", None):
        return list(STRATEGIES)
    if method not in BY_NAME:
        raise UsageError(f"Unknown method '{method}'. Choose from: auto, {', '.join(s.name for s in STRATEGIES)}")
    return [BY_NAME[method]]
