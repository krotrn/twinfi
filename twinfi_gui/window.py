"""Main window: header, tabs, toasts, background work and periodic refresh."""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from gi.repository import Adw, Gio, GLib, Gtk

from .backend import Result, TwinfiBackend
from .compat import Spinner, adaptive_tabs, esc, toolbar
from .helpers import HIDDEN_POLL_INTERVAL, POLL_INTERVAL
from .pages.clients import ClientsPage
from .pages.hotspot import HotspotPage
from .pages.settings import SettingsPage
from .share import ShareDialog

if TYPE_CHECKING:
    from .app import AppTray


class TwinfiWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, backend: TwinfiBackend):
        super().__init__(application=app, title="Hotspot", default_width=640, default_height=760)
        self.set_size_request(360, 480)
        self.backend = backend
        self.data: Dict[str, Any] = {}
        self.detect: Dict[str, Any] = {}
        self.busy = False
        self._refreshing = False
        self._last_refresh = 0.0
        self.tray: Optional[AppTray] = None  # set by the app when a system tray shows its icon
        self._told_about_tray = False

        self.hotspot_page = HotspotPage(self)
        self.clients_page = ClientsPage(self)
        self.settings_page = SettingsPage(self)
        self.pages = (self.hotspot_page, self.clients_page, self.settings_page)

        self.stack = Adw.ViewStack()
        for page, name, title, icon in (
            (self.hotspot_page, "hotspot", "Hotspot", "network-wireless-hotspot-symbolic"),
            (self.clients_page, "clients", "Devices", "computer-symbolic"),
            (self.settings_page, "settings", "Settings", "emblem-system-symbolic"),
        ):
            # add_titled + set_icon_name instead of add_titled_with_icon (libadwaita 1.2)
            self.stack.add_titled(page.widget, name, title).set_icon_name(icon)

        header = Adw.HeaderBar()
        tab_bar = adaptive_tabs(self, header, self.stack)
        self.spinner = Spinner()
        header.pack_start(self.spinner.widget)
        menu = Gio.Menu()
        menu.append("Refresh", "win.refresh")
        menu.append("About twinfi", "app.about")
        menu.append("Quit", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu"))

        self.toasts = Adw.ToastOverlay()
        self.toasts.set_child(self.stack)
        self.set_content(toolbar(header, self.toasts, tab_bar))

        refresh = Gio.SimpleAction.new("refresh", None)
        refresh.connect("activate", lambda *_: self.refresh())
        self.add_action(refresh)

        self.refresh()
        self.run_async(self.backend.detect, self._on_detect)
        self._poll_id = GLib.timeout_add_seconds(POLL_INTERVAL, self._on_poll)
        self.connect("close-request", self._on_close)
        self.connect("notify::visible", self._on_visible)

    # ── background work ───────────────────────────────────────────────────────

    def run_async(
        self,
        work: Callable[[], Any],
        done: Optional[Callable[[Any], object]] = None,
        on_error: Optional[Callable[[Exception], Any]] = None,
    ) -> None:
        """Run ``work()`` in a thread, then ``done(result)`` on the main loop.

        If ``work`` raises, ``done`` still runs, with ``on_error(exc)`` (or None),
        so the window can't stay busy forever.
        """

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:
                logging.getLogger(__name__).exception("Background task failed")
                result = on_error(exc) if on_error is not None else None
            if done is not None:
                finish = done

                def deliver() -> bool:
                    finish(result)
                    return False

                GLib.idle_add(deliver)

        threading.Thread(target=runner, daemon=True).start()

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.spinner.set_busy(busy)
        self.hotspot_page.toggle.set_sensitive(not busy)
        self.update_tray()

    def run_privileged(self, work: Callable[[], Result], on_success: Optional[Callable[[], object]] = None) -> None:
        """Run a privileged backend call, show its outcome as a toast and refresh."""
        if self.busy:
            self.toast("Please wait for the current action to finish.")
            return
        self.set_busy(True)

        def done(result: Result) -> None:
            self.set_busy(False)
            if result.message:
                self.toast(result.message)
            if result.ok and on_success:
                on_success()
            self.refresh()

        self.run_async(work, done, failed_result)

    # ── refresh ───────────────────────────────────────────────────────────────

    def _on_poll(self) -> bool:
        # Hidden in the tray, the status only feeds the tray icon: check less often.
        if self.get_visible() or time.monotonic() - self._last_refresh >= HIDDEN_POLL_INTERVAL:
            self.refresh()
        return True

    def _on_visible(self, *_: object) -> None:
        if self.get_visible():
            self.refresh()

    def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        self._last_refresh = time.monotonic()
        self.run_async(self.backend.status, self._on_status)

    def _on_status(self, data: Dict[str, Any]) -> None:
        self._refreshing = False
        self.data = data or {}
        for page in self.pages:
            page.update(self.data, self.detect)
        self.update_tray()

    def _on_detect(self, detect: Dict[str, Any]) -> None:
        self.detect = detect or {}
        self.settings_page.update_hardware(self.detect)
        self.hotspot_page.update(self.data, self.detect)

    def _on_close(self, *_: object) -> bool:
        if self.tray is not None and self.tray.available:
            # Keep running in the tray; Quit (menu, tray or Ctrl+Q) exits.
            self.set_visible(False)
            if not self._told_about_tray:
                self._told_about_tray = True
                self.toast("twinfi keeps running in the system tray. Choose Quit there to close it.")
            return True
        GLib.source_remove(self._poll_id)
        return False

    # ── system tray ───────────────────────────────────────────────────────────

    def update_tray(self) -> None:
        if self.tray is not None:
            self.tray.update(self.data, self.busy)

    def toggle_visible(self, token: Optional[str] = None) -> None:
        """Tray click: hide the window if it's in front, otherwise bring it up."""
        if self.get_visible() and self.is_active():
            self.set_visible(False)
            return
        if token:
            self.set_startup_id(token)  # xdg-activation on Wayland
        self.present()

    # ── helpers for pages ─────────────────────────────────────────────────────

    def toast(self, message: str) -> None:
        if not self.get_visible():
            # Hidden in the tray: a desktop notification instead of a toast.
            notification = Gio.Notification.new("Hotspot")
            notification.set_body(message)
            app = self.get_application()
            if app is not None:
                app.send_notification("twinfi", notification)
            return
        toast = Adw.Toast.new(esc(message))
        toast.set_timeout(4)
        self.toasts.add_toast(toast)

    def show_page(self, name: str) -> None:
        self.stack.set_visible_child_name(name)

    def share(self) -> None:
        """Show the share dialog; reading the saved password needs authentication."""
        if self.busy:
            return
        self.set_busy(True)

        def done(result: Result) -> None:
            self.set_busy(False)
            if not result.ok:
                self.toast(result.message)
                return
            settings = result.data.get("settings", {})
            # "join": the running network's details (the profile may have changed since it started).
            join = result.data.get("join") or {
                "ssid": settings.get("ssid"),
                "password": result.data.get("password"),
                "hidden": bool(settings.get("hidden")),
            }
            if not join.get("password"):
                self.toast("No password is set yet; start the hotspot once to generate one.")
                return
            ShareDialog(
                self, join["ssid"], join["password"], bool(join.get("hidden")), bool(join.get("restart_needed"))
            ).present()

        self.run_async(self.backend.secrets, done, failed_result)


def failed_result(exc: Exception) -> Result:
    return Result(False, f"Something went wrong: {exc}")


class MissingTwinfiWindow(Adw.ApplicationWindow):
    """Shown instead of exiting silently when the CLI isn't installed."""

    def __init__(self, app: Adw.Application, path: str):
        super().__init__(application=app, title="Hotspot", default_width=460, default_height=400)
        page = Adw.StatusPage(
            icon_name="dialog-warning-symbolic",
            title="twinfi is not installed",
            description=f"The twinfi command was not found at {esc(path)}.\n"
            "Install it from https://github.com/krotrn/twinfi",
            vexpand=True,
        )
        self.set_content(toolbar(Adw.HeaderBar(), page))
