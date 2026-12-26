"""Find the lost WiFi again while the hotspot runs, as phones do.

A card that uses one channel at a time can't join a network on another channel
than the hotspot's. So while the WiFi is missing, the hotspot stays up and the
watcher looks for it now and then. Only once a network this computer would join
is there does the hotspot make room, and start again on that network's channel.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Set, Tuple

from ..hw import capability, interfaces
from ..net import channels, nm
from ..state import HotspotState

LOST_GRACE = 20.0  # it may just be roaming
LOOK_MAX = 160.0  # looks come at most this far apart; each takes the card off its channel for moments
RETRY_MIN, RETRY_MAX = 300.0, 3600.0  # between two times the hotspot makes room and the WiFi doesn't come
JOIN_SECONDS = 30.0  # how long the hotspot stays away for it
BLIND_AFTER = 3  # looks in a row that failed: this card can't look while it runs a hotspot
# Without NetworkManager it isn't known whether the user disconnected the WiFi: after so many times in vain, they did.
TRIES_UNKNOWN = 3
LOST = "the WiFi connection was lost"


class Rejoin:
    def __init__(self) -> None:
        self.ssid: Optional[str] = None  # the network this computer was on; "": it waited for any, in vain
        self._begin()

    def _begin(self) -> None:
        self.leaving = False  # the hotspot makes room now
        self._target: Optional[str] = None  # the network it does so for
        self._uuid: Optional[str] = None  # NetworkManager's connection to it; None: any, "": it has no say
        self._next: Optional[float] = None  # when to look
        self._gap = LOST_GRACE
        self._retry = RETRY_MIN
        self._tries = 0  # how often it made room
        self._unseen = 0  # looks in a row that failed
        self._refused: Set[str] = set()  # networks that didn't connect though there was room
        self._asked: Set[str] = set()  # networks asked to join on the hotspot's own channel

    def look(self, st: HotspotState, linked: bool, now: float) -> Optional[str]:
        """Why the hotspot ``st`` should make room for the WiFi now, if it should. ``linked``: it is connected."""
        self.ssid = st.sta_ssid_at_start or self.ssid or st.start_options.get("wifi")
        in_the_way = st.same_channel_required and st.ap_interface != st.base_interface
        if linked or not in_the_way or self.ssid is None:
            self._begin()
            return None
        if self._next is None:
            self._next = now + LOST_GRACE
        if now < self._next:
            return None
        self._gap = min(self._gap * 2, LOOK_MAX)
        self._next = now + self._gap
        why = self._find(st)
        self.leaving = why is not None
        return why

    def made_room(self, iface: str, now: float) -> None:
        """The hotspot is down for the network found: have it joined now, where NetworkManager does that;
        elsewhere it happens by itself. Should it not connect, the next time is a while later."""
        self._join(iface)
        if self._target:
            self._refused.add(self._target)  # until it connects, which begins anew
        self._tries += 1
        self._next = now + self._retry
        self._retry = min(self._retry * 2, RETRY_MAX)

    def not_now(self) -> None:
        """The hotspot couldn't be stopped: if that was to make room, look again at once."""
        if self.leaving:
            self.leaving = False
            self._next = 0.0

    def _find(self, st: HotspotState) -> Optional[str]:
        iface = st.base_interface
        known = nm.joins_by_itself(iface)
        if known is None:  # NetworkManager has no say
            known = {self.ssid: ""} if self.ssid and self._tries < TRIES_UNKNOWN else {}
        if not known:
            return None
        seen = interfaces.scan(iface, *([self.ssid] if self.ssid in known else []))
        if seen is None:
            self._unseen += 1
            if self._unseen < BLIND_AFTER:
                return None
            self._target = self.ssid
            self._uuid = known.get(_as_saved(self.ssid, known)) if self.ssid else None
            return LOST
        self._unseen = 0
        for one in seen:
            one.ssid = _as_saved(one.ssid or "", known)
        network = self._best(st, seen, known)
        channel = channels.from_freq(network.freq) if network else None
        if network is None or network.ssid is None or channel is None:
            return None
        self._target, self._uuid = network.ssid, known[network.ssid]
        if channel.number == st.channel and network.ssid not in self._asked:
            self._asked.add(network.ssid)  # the hotspot isn't in the way there
            self._join(iface)
            return None
        return f"your WiFi '{network.ssid}' is back, on channel {channel.number}"

    def _best(
        self, st: HotspotState, seen: List[interfaces.StaLink], known: Dict[str, str]
    ) -> Optional[interfaces.StaLink]:
        """The network to join: one that didn't fail to connect, the one this computer was on, one on the hotspot's
        channel, one on a channel it can follow to, the strongest. A network this computer wasn't on counts only
        where the hotspot can follow: it would stay down."""
        there = [network for network in seen if network.ssid in known]
        if not there:
            return None
        own = _as_saved(self.ssid or "", known)
        allowed = channels.allowed_channels(capability.probe(st.base_interface).ap_frequencies)

        def can_follow(network: interfaces.StaLink) -> bool:
            return channels.hosting_problem(channels.from_freq(network.freq), allowed) is None

        def rank(network: interfaces.StaLink) -> Tuple[bool, bool, bool, bool, int]:
            channel = channels.from_freq(network.freq)
            here = channel is not None and channel.number == st.channel
            fresh = network.ssid not in self._refused
            return fresh, network.ssid == own, here, can_follow(network), network.signal_dbm or -100

        return max((one for one in there if one.ssid == own or can_follow(one)), key=rank, default=None)

    def _join(self, iface: str) -> None:
        if self._uuid is None:
            nm.join_any_wifi(iface)
        elif self._uuid:
            nm.join_wifi(iface, self._uuid)


def _as_saved(name: str, known: Dict[str, str]) -> str:
    """``name`` as NetworkManager has it. One that isn't UTF-8 has U+FFFD here, and a guess or "?" there."""
    if "\ufffd" not in name or name in known:
        return name
    pattern = re.compile("".join(r"[^\x00-\x3e\x40-\x7f]+" if char == "\ufffd" else re.escape(char) for char in name))
    return next((saved for saved in known if pattern.fullmatch(saved)), name)
