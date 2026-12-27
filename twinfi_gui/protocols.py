"""What the pages and the window need from each other, as types.

The pages are given the window and the window is given the tray, but neither
imports the other's module: they use these interfaces, which keeps the
modules free of import cycles.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional, Protocol, TypeVar

from twinfi_cli.schema import Join, PhoneJson, Status, UsageDays

from .backend import Result, TwinfiBackend
from .connecting import Connecting
from .helpers import SpeedTracker

if TYPE_CHECKING:
    from gi.repository import Gtk

T = TypeVar("T")


class Tray(Protocol):
    """The app's tray icon (``app.AppTray``)."""

    @property
    def available(self) -> bool:
        """Whether a tray is showing the icon."""
        raise NotImplementedError  # a protocol: nothing calls this

    def update(self, data: Optional[Status], busy: bool) -> None:
        """Show the hotspot's state (``data`` None: unknown) and whether an action runs."""

    def set_hide_when_off(self, hide: bool) -> None:
        """Let the panel hide the icon while the hotspot is off."""


class TrayOwner(Protocol):
    """What the tray asks of the app (``app.TwinfiApp``)."""

    def on_tray_change(self, available: bool) -> None:
        """A tray started (``available``) or stopped showing the icon."""

    def quit(self) -> None:
        """Quit the app."""


class Window(Protocol):
    """The main window (``window.TwinfiWindow``) as the pages use it."""

    backend: TwinfiBackend
    data: Optional[Status]  # the last `twinfi status --json`; None until it worked
    usage: Optional[UsageDays]  # the last `twinfi usage --json`; None until it worked
    speeds: SpeedTracker
    tray: Optional[Tray]
    news: str  # which news about devices to give (helpers.NEWS)

    @property
    def doing(self) -> str:
        """What is being done to the hotspot itself, such as "Starting…"; "" for nothing."""
        raise NotImplementedError  # a protocol: nothing calls this

    def run_async(self, work: Callable[[], T], done: Callable[[T], object], on_error: Callable[[Exception], T]) -> None:
        """Run ``work`` in a thread, then ``done`` with its result (or ``on_error``'s) on the main loop."""

    def run_privileged(
        self,
        at: Optional[Gtk.Widget],
        work: Callable[[], Result],
        on_success: Optional[Callable[[], object]] = None,
        undo: Optional[Callable[[], Result]] = None,
        on_failure: Optional[Callable[[Result], object]] = None,
        doing: str = "",
        beside: bool = False,
    ) -> None:
        """Run a pkexec ``work`` once those before it ended; report its outcome, offering to ``undo`` it, and
        refresh. The control ``at`` is marked until then, and its page keeps what the user chose. ``doing``: to the
        hotspot itself. ``on_failure`` tells a failure in place of the usual message. ``beside``: don't wait for
        the others, nor let them wait."""

    def connect_vpn(self, name: str, attempt: Connecting) -> None:
        """Connect the VPN ``name``, telling ``attempt`` how it goes."""

    def show_log(self, name: str, attempt: Connecting) -> None:
        """A dialog with what happens while the VPN ``name`` is connected."""

    def refresh(self) -> None:
        """Read the status again now."""

    def toast(self, message: str) -> None:
        """Show a short message (a notification while the window is hidden)."""

    def save_file(self, name: str, text: str, private: bool = False) -> None:
        """Ask where to save ``text``, suggesting ``name``, and save it there; ``private``: for this user only."""

    def open_file(self, chosen: Callable[[str], object]) -> None:
        """Ask for a file, and call ``chosen`` with the text in it."""

    def add_vpn(self, added: Callable[[str], object]) -> None:
        """Ask for a VPN's file and what it doesn't say, add the VPN, and call ``added`` with its name."""

    def show_page(self, name: str) -> None:
        """Switch to the tab called ``name``."""

    def show_device(self, mac: str) -> None:
        """Open the page of a connected device."""

    def show_join(self, join: Join, title: str, note: str = "") -> None:
        """A dialog with the QR code and password of a network."""

    def show_phone_page(self, phones: PhoneJson) -> None:
        """A dialog with the address of the page phones control the hotspot with, and its password if new."""

    def share(self, at: Optional[Gtk.Widget] = None) -> None:
        """Open the Share dialog; ``at`` is the control that was clicked."""
