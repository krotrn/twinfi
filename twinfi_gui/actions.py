"""The order in which what the user clicked runs, and which status may be shown after it."""

from __future__ import annotations

from collections import deque
from typing import Callable, Deque


class ActionQueue:
    """Runs one action at a time, in the order they were clicked."""

    def __init__(self) -> None:
        self._waiting: Deque[Callable[[], object]] = deque()
        self.busy = False

    def add(self, start: Callable[[], object]) -> None:
        """``start`` it now, or once those before it have ended."""
        if self.busy:
            self._waiting.append(start)
        else:
            self.busy = True
            start()

    def next(self) -> None:
        """The one that ran has ended."""
        self.busy = bool(self._waiting)
        if self._waiting:
            self._waiting.popleft()()


class Refresher:
    """Reads the status with ``read``, once at a time. A status that was on its way when an action
    ended may show how things were before: it is dropped, and read again."""

    def __init__(self, read: Callable[[], object]) -> None:
        self._read = read
        self._reading = self._outdated = False

    def refresh(self) -> None:
        """Unless an answer is on its way."""
        if not self._reading:
            self._reading = True
            self._read()

    def refresh_now(self) -> None:
        """After a change: nothing read before now counts."""
        self._outdated = self._reading
        self.refresh()

    def arrived(self) -> bool:
        """An answer is here: whether to show it."""
        self._reading = False
        if not self._outdated:
            return True
        self.refresh_now()
        return False
