"""twinfi-gtk: application bootstrap."""

import os
import sys
from typing import Callable, Dict, List, Optional, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib  # noqa: E402

from twinfi_cli import __version__  # noqa: E402
from twinfi_cli.schema import Status  # noqa: E402

from .backend import TwinfiBackend  # noqa: E402
from .compat import ICONS_DIR, ensure_font_dpi, load_styles, register_bundled_icons, show_about  # noqa: E402
from .helpers import (  # noqa: E402
    APP_ID,
    SHORTCUTS,
    TRAY_ICONS,
    band_change,
    band_label,
    load_gui_prefs,
    restart_command,
    tray_icons_installed,
    tray_state,
    tray_status,
)
from .protocols import TrayOwner  # noqa: E402
from .tray.item import TrayIcon  # noqa: E402
from .tray.pixmaps import Pixmap, svg_pixmaps  # noqa: E402
from .window import MissingTwinfiWindow, TwinfiWindow  # noqa: E402

TRAY_GRACE = 3  # seconds a --background start waits for a tray before showing the window


class AppTray:
    """The tray icon for one window: status as icon and tooltip, plus a menu."""

    def __init__(self, app: TrayOwner, window: TwinfiWindow):
        self.app, self.window = app, window
        self.hide_when_off = bool(load_gui_prefs().get("tray_hide_when_off"))
        # Pictures for trays that can't look up the icon by name, and the only
        # picture when the icons aren't installed in the system theme: the same
        # icons in a grey that reads on light and dark panels.
        self.pixmaps: Dict[str, List[Pixmap]] = {}
        for name in TRAY_ICONS:
            try:
                svg = (ICONS_DIR / "hicolor/symbolic/apps" / f"{name}.svg").read_text()
            except OSError:
                svg = ""
            self.pixmaps[name] = svg_pixmaps(svg.replace("#2e3436", "#bebebe").encode()) if svg else []
        self.icon = TrayIcon(
            "twinfi",
            "Hotspot (twinfi)",
            window.toggle_visible,
            self._on_menu,
            app.on_tray_change,
            use_icon_names=tray_icons_installed(),
        )
        window.tray = self
        self.update(None, False)

    @property
    def available(self) -> bool:
        return self.icon.available

    def update(self, data: Optional[Status], busy: bool) -> None:
        icon, title, body, items = tray_state(data, busy)
        status = tray_status(data, busy, self.hide_when_off)
        self.icon.update(icon, title, body, items, self.pixmaps[icon], status)

    def set_hide_when_off(self, hide: bool) -> None:
        """Let the panel hide the icon while the hotspot is off (applies at once)."""
        self.hide_when_off = hide
        self.window.update_tray()

    def _on_menu(self, key: str) -> None:
        window = self.window
        if key == "toggle":
            window.hotspot_page.toggle_hotspot()
        elif key == "share":
            window.present()
            window.share()
        elif key in ("devices", "settings"):
            window.show_page("clients" if key == "devices" else "settings")
            window.present()
        elif key.startswith("profile:"):
            name = key.split(":", 1)[1]
            window.run_privileged(None, lambda: window.backend.use_profile(name))
        elif key.startswith("band:"):
            changes = band_change(window.data.get("config") if window.data else None, key.split(":", 1)[1])
            window.run_privileged(
                None, lambda: window.backend.set_config(changes, success=f"Band set to {band_label(changes['band'])}.")
            )
        elif key == "autostart":
            autostart = window.data.get("autostart") if window.data else None
            enabled = not (autostart and autostart.get("enabled"))
            window.run_privileged(None, lambda: window.backend.set_autostart(enabled))
        elif key == "show":
            window.present()
        elif key == "quit":
            self.app.quit()

    def close(self) -> None:
        self.icon.close()


class TwinfiApp(Adw.Application):
    def __init__(self, backend: TwinfiBackend, background: bool = False, page: str = ""):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.backend = backend
        self.page = page  # the tab the window opens on; "": the first
        self.background = background  # start hidden in the tray (e.g. at login)
        self.tray: Optional[AppTray] = None
        self.again: Optional[List[str]] = None  # the command to run once it has quit: itself, updated
        self.connect("activate", self._on_activate)
        actions: List[Tuple[str, Callable[[Gio.SimpleAction, Optional[GLib.Variant]], None]]] = [
            ("quit", lambda _action, _parameter: self.quit()),
            ("about", lambda _action, _parameter: show_about(self.get_active_window(), __version__, APP_ID)),
            # A "device joined" notification's click.
            ("show-devices", lambda _action, _parameter: self.show_page("clients")),
            # `twinfi-gtk --settings` while the app runs.
            ("show-settings", lambda _action, _parameter: self.show_page("settings")),
        ]
        device = Gio.SimpleAction.new("show-device", GLib.VariantType.new("s"))  # a new one's notification
        device.connect("activate", self._on_show_device)
        self.add_action(device)
        for name, callback in actions:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        for shortcut in SHORTCUTS:
            if shortcut.action:
                self.set_accels_for_action(shortcut.action, list(shortcut.accels))

    def restart(self, hidden: bool) -> bool:
        """Quit and start the version an update installed; False if it isn't found."""
        self.again = restart_command(sys.argv[0], hidden)
        if self.again is None:
            return False
        self.quit()
        return True

    def _on_show_device(self, _action: Gio.SimpleAction, mac: Optional[GLib.Variant]) -> None:
        if mac is not None:
            self.show_page("clients", mac.get_string())

    def show_page(self, name: str, mac: Optional[str] = None) -> None:
        """Bring the main window up on the tab called ``name``, or the page of the device ``mac``."""
        window = next((w for w in self.get_windows() if isinstance(w, TwinfiWindow)), None)
        if window is not None:
            window.show_page(name)
            if mac is not None:
                window.show_device(mac)
            window.present()

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        register_bundled_icons(APP_ID)
        load_styles()
        ensure_font_dpi()

    def do_shutdown(self) -> None:
        if self.tray is not None:
            self.tray.close()
        Adw.Application.do_shutdown(self)

    def _on_activate(self, app: Adw.Application) -> None:
        window = self.get_active_window()
        if window is not None:
            window.present()
        elif not self.backend.available():
            MissingTwinfiWindow(app, self.backend.twinfi).present()
        else:
            window = TwinfiWindow(app, self.backend, self.restart)
            tray = self.tray = AppTray(self, window)
            if self.background:
                # Show the window after all if no tray turns up to hold the icon.
                def check_tray() -> bool:
                    self.on_tray_change(tray.available)
                    return False

                GLib.timeout_add_seconds(TRAY_GRACE, check_tray)
            else:
                if self.page:
                    window.show_page(self.page)
                window.present()

    def on_tray_change(self, available: bool) -> None:
        """Never leave the app running with neither a window nor a tray icon."""
        window = self.tray.window if self.tray else None
        if not available and window is not None and not window.get_visible():
            window.present()


def main() -> None:
    options = sys.argv[1:]
    settings = "--settings" in options
    app = TwinfiApp(TwinfiBackend(), background="--background" in options, page="settings" if settings else "")
    if settings and app.register(None) and app.get_is_remote():
        app.activate_action("show-settings", None)  # in the one that runs; run() brings its window up
    code = app.run(sys.argv[:1])
    if app.again is not None:
        os.execv(app.again[0], app.again)
    raise SystemExit(code)
