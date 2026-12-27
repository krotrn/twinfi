"""How far a VPN's connection is, and its log: what the app shows while ``vpn connect --log`` runs."""

from __future__ import annotations

from collections import deque
from typing import Callable, Deque, List

from twinfi_cli.schema import VPN_STEP

MOST_LINES = 1000  # of the log; the oldest go first


class Connecting:
    """One attempt to connect a VPN. It is told each line the command prints."""

    def __init__(self, started: float) -> None:
        self._started = started  # by a clock that only goes forward
        self.step = "Connecting"
        self.lines: Deque[str] = deque(maxlen=MOST_LINES)
        self.begun = False  # the command connects it: from now on, disconnecting it cancels that
        self.cancelled = False
        self.over = False
        self.error = ""  # why it failed
        self._followers: List[Callable[[str], object]] = []

    def follow(self, heard: Callable[[str], object]) -> None:
        """``heard`` gets every line, those from before too."""
        for line in self.lines:
            heard(line)
        self._followers.append(heard)

    def heard(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        if line.startswith(VPN_STEP):
            self.begun = True
            self.step = line[len(VPN_STEP) :]
        self._add(line)

    def _add(self, line: str) -> None:
        self.lines.append(line)
        for each in self._followers:
            each(line)

    def ended(self, error: str = "") -> None:
        """``error``: why it isn't connected; "" if it is."""
        self.over = True
        self.error = "" if self.cancelled else error
        self._add("Cancelled" if self.cancelled else error or "Connected")

    def about(self, now: float) -> str:
        if self.cancelled:
            return "Cancelling…"
        return f"{self.step}… {max(0, int(now - self._started))} s"
