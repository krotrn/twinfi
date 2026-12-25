"""Exception hierarchy.

Every expected failure is raised as an :class:`TwinfiError`. The CLI entrypoint is
the only place that turns one into a message and an exit code, so library code
never calls ``sys.exit`` and can be reused (GUI, watcher, tests).
"""

from __future__ import annotations

from typing import Iterable, List, Optional


class TwinfiError(Exception):
    exit_code = 1

    def __init__(self, message: str, hints: Optional[Iterable[str]] = None):
        super().__init__(message)
        self.message = message
        self.hints: List[str] = list(hints or [])


class UsageError(TwinfiError):
    """Bad arguments or invalid configuration values."""

    exit_code = 2


class PermissionDenied(TwinfiError):
    exit_code = 4


class HardwareError(TwinfiError):
    """The radio cannot do what was asked (no AP mode, DFS channel, ...)."""


class SetupError(TwinfiError):
    """A step of bringing the hotspot up or down failed."""


class SettingsLost(SetupError):
    """The settings that keep the devices of a hotspot to a VPN are damaged or gone: only the wall still says so,
    or, once that hotspot is gone too (``taken_down``), the mark it left."""

    def __init__(self, taken_down: bool = False) -> None:
        anew = "start with what is left: sudo twinfi start" if taken_down else "run sudo twinfi stop and start again"
        super().__init__(
            "The settings of the hotspot, whose devices are kept to a VPN, are damaged or gone.",
            hints=["Put them back: sudo twinfi restore FILE", f"Or {anew}"],
        )


class AlreadyRunning(TwinfiError):
    exit_code = 3
