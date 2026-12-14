"""What the pages and the window need from each other, as types.

The pages are given the window and the window is given the tray, but neither
imports the other's module: they use these interfaces, which keeps the
modules free of import cycles.
"""

from __future__ import annotations

from typing import Callable, Optional, Protocol, TypeVar

from twinfi_cli.schema import Status

from .backend import Result, TwinfiBackend

T = TypeVar("T")


class Tray(Protocol):
    """The app's tray icon (``app.AppTray``)."""

    @property
    def available(self) -> bool: ...

    def update(self, data: Optional[Status], busy: bool) -> None: ...

    def set_hide_when_off(self, hide: bool) -> None: ...


class TrayOwner(Protocol):
    """What the tray asks of the app (``app.TwinfiApp``)."""

    def on_tray_change(self, available: bool) -> None: ...

    def quit(self) -> None: ...


class Window(Protocol):
    """The main window (``window.TwinfiWindow``) as the pages use it."""

    backend: TwinfiBackend
    data: Optional[Status]  # the last `twinfi status --json`; None until it worked
    busy: bool
    tray: Optional[Tray]

    def run_async(
        self, work: Callable[[], T], done: Callable[[T], object], on_error: Callable[[Exception], T]
    ) -> None: ...

    def run_privileged(self, work: Callable[[], Result], on_success: Optional[Callable[[], object]] = None) -> None: ...

    def refresh(self) -> None: ...

    def toast(self, message: str) -> None: ...

    def show_page(self, name: str) -> None: ...

    def share(self) -> None: ...
