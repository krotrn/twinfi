"""Main window: header, tabs, toasts, background work and periodic refresh."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, List, NamedTuple, Optional, TypeVar

from gi.repository import Adw, Gio, GLib, Gtk

from twinfi_cli import __version__
from twinfi_cli.config.vpnfile import name_for
from twinfi_cli.core.errors import UsageError
from twinfi_cli.schema import ClientJson, Detect, Join, PhoneJson, Status, UsageDays

from . import vpnfile
from .actions import ActionQueue, Refresher
from .backend import Result, TwinfiBackend
from .compat import (
    Spinner,
    Working,
    app_layout,
    ask_what_to_open,
    ask_where_to_save,
    describe,
    esc,
    open_address,
    show_shortcuts_in,
    toolbar,
)
from .connecting import Connecting
from .guide import Guide
from .helpers import (
    HIDDEN_POLL_INTERVAL,
    POLL_INTERVAL,
    USAGE_INTERVAL,
    CapTracker,
    JoinTracker,
    KnownDevices,
    ScreenTimeTracker,
    SpeedTracker,
    TotalCapTracker,
    capped_message,
    joined_message,
    load_gui_prefs,
    new_issue_url,
    new_message,
    news_choice,
    save_gui_prefs,
    wants_guide,
)
from .logview import LogDialog
from .pages.clients import ClientsPage
from .pages.hotspot import HotspotPage
from .pages.settings import SettingsPage
from .pages.usage import UsagePage
from .protocols import Tray
from .share import PhoneDialog, ShareDialog
from .updated import UpdateNotice

T = TypeVar("T")
TOAST_SECONDS = 4
TOAST_BUTTON_SECONDS = 10  # time to read it and reach its button


class ToastButton(NamedTuple):
    label: str
    clicked: Callable[[], object]


@dataclass
class Running:
    """What the user clicked, until a status read after it ended shows what came of it."""

    at: Optional[Gtk.Widget]  # the control; None: from a toast, a dialog or the tray
    doing: str  # to the hotspot itself, such as "Starting…"
    mark: Optional[Working]
    ended: bool = False


class TwinfiWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, backend: TwinfiBackend, restart: Optional[Callable[[bool], bool]] = None):
        super().__init__(application=app, title="Hotspot", default_width=920, default_height=760)
        self.set_size_request(360, 480)
        self.backend = backend
        self._restart = restart  # start the app again, hidden or not; None: it can't
        self._restart_wanted = False
        self.data: Optional[Status] = None  # None until `twinfi status` worked
        self.detect: Optional[Detect] = None
        self.usage: Optional[UsageDays] = None  # None until `twinfi usage` worked
        self.speeds = SpeedTracker()
        self._usage_read = float("-inf")
        self._queue = ActionQueue()
        self._running: List[Running] = []
        self._status = Refresher(self._read_status)
        self._last_refresh = 0.0
        self.tray: Optional[Tray] = None  # set by the app when a system tray shows its icon
        self._told_about_tray = False
        self.guide: Optional[Guide] = None  # the last one opened
        self._joins = JoinTracker()
        self._caps = CapTracker()
        self._total_cap = TotalCapTracker()
        self._screen_times = ScreenTimeTracker()
        prefs = load_gui_prefs()
        self._known = KnownDevices(prefs.get("known_devices"))
        self.news = news_choice(prefs)  # the Settings tab changes it

        self.hotspot_page = HotspotPage(self)
        self.clients_page = ClientsPage(self)
        self.usage_page = UsagePage(self)
        self.settings_page = SettingsPage(self)
        self.pages = (self.hotspot_page, self.clients_page, self.usage_page, self.settings_page)

        self.stack = Adw.ViewStack()
        for page, name, title, icon in (
            (self.hotspot_page, "hotspot", "Hotspot", "network-wireless-hotspot-symbolic"),
            (self.clients_page, "clients", "Devices", "computer-symbolic"),
            (self.usage_page, "usage", "Usage", "network-transmit-receive-symbolic"),
            (self.settings_page, "settings", "Settings", "emblem-system-symbolic"),
        ):
            # add_titled + set_icon_name instead of add_titled_with_icon (libadwaita 1.2)
            self.stack.add_titled(page.widget, name, title).set_icon_name(icon)

        self.spinner = Spinner()
        self.toasts = Adw.ToastOverlay()
        self.last_toast: Optional[Adw.Toast] = None
        self._toast_buttons: List[Callable[[], object]] = []  # each toast's says which one is its own
        self.update_notice = UpdateNotice(self._on_restart)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.update_notice.widget)
        content.append(self.stack)
        self.toasts.set_child(content)
        device = self.clients_page.device
        tiles = [
            each.widget for each in (self.hotspot_page.tiles, device.tiles, device.used_tiles, self.usage_page.tiles)
        ]
        self.set_content(app_layout(self, self._header(), self.stack, self.toasts, (self.hotspot_page.card,), tiles))

        self._add_actions()

        self.refresh()
        self.run_async(self.backend.detect, self._on_detect, _no_document)
        self._poll_id = GLib.timeout_add_seconds(POLL_INTERVAL, self._on_poll)
        self.connect("close-request", self._on_close)
        self.connect("notify::visible", self._on_visible)

    def _header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()
        header.pack_start(self.spinner.widget)
        menu = Gio.Menu()
        menu.append("Refresh", "win.refresh")
        menu.append("Setup Guide…", "win.guide")
        menu.append("Keyboard Shortcuts", "win.show-help-overlay")
        menu.append("Report a Problem…", "win.report")
        menu.append("About twinfi", "app.about")
        menu.append("Quit", "app.quit")
        button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu")
        describe(button, "Menu")
        header.pack_end(button)
        return header

    def _add_actions(self) -> None:
        def show(_action: Gio.SimpleAction, name: Optional[GLib.Variant]) -> None:
            if name is not None:
                self.show_page(name.get_string())

        def press(_action: Gio.SimpleAction, number: Optional[GLib.Variant]) -> None:
            if number is not None:
                self._toast_buttons[number.get_int32()]()

        toast_button = Gio.SimpleAction.new("toast-button", GLib.VariantType.new("i"))
        toast_button.connect("activate", press)
        self.add_action(toast_button)
        refresh = Gio.SimpleAction.new("refresh", None)
        refresh.connect("activate", lambda *_: self.refresh())
        page = Gio.SimpleAction.new("show-page", GLib.VariantType.new("s"))
        page.connect("activate", show)
        guide = Gio.SimpleAction.new("guide", None)
        guide.connect("activate", lambda *_: self.show_guide())
        report = Gio.SimpleAction.new("report", None)
        report.connect("activate", lambda *_: self.report_problem())
        for action in (refresh, page, guide, report):
            self.add_action(action)
        show_shortcuts_in(self)

    # ── background work ───────────────────────────────────────────────────────

    def run_async(self, work: Callable[[], T], done: Callable[[T], object], on_error: Callable[[Exception], T]) -> None:
        """Run ``work()`` in a thread, then ``done(result)`` on the main loop.

        If ``work`` raises, ``done`` still runs, with ``on_error(exc)``, so the
        window can't stay busy forever.
        """

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:
                logging.getLogger(__name__).exception("Background task failed")
                result = on_error(exc)

            def deliver() -> bool:
                done(result)
                return False

            GLib.idle_add(deliver)

        threading.Thread(target=runner, daemon=True).start()

    @property
    def busy(self) -> bool:
        return bool(self._running)

    @property
    def doing(self) -> str:
        """What is being done to the hotspot itself; "" for nothing."""
        return next((each.doing for each in self._running if each.doing), "")

    def _show_running(self) -> None:
        self.spinner.set_busy(self.busy)
        self.hotspot_page.show_card(self.data, self.doing)
        self.update_tray()

    def _act(
        self,
        at: Optional[Gtk.Widget],
        work: Callable[[], Result],
        done: Callable[[Result], object],
        doing: str = "",
        beside: bool = False,
    ) -> None:
        """Run ``work`` after what was clicked before it (or ``beside`` that), then ``done``. ``at`` shows so
        from now on."""
        if at is not None and any(each.at is at for each in self._running):
            return  # clicked twice
        running = Running(at, doing, Working(at) if at is not None else None)
        self._running.append(running)
        self._show_running()

        def ended(result: Result) -> None:
            running.ended = True
            try:
                done(result)
            finally:
                self.refresh_now()
                if not beside:
                    self._queue.next()

        if beside:
            self.run_async(work, ended, failed_result)
        else:
            self._queue.add(lambda: self.run_async(work, ended, failed_result))

    def _settle(self) -> None:
        """The status is one read after these ended: their controls show what came of them."""
        for each in [each for each in self._running if each.ended]:
            self._running.remove(each)
            if each.mark is not None:
                each.mark.end()
        self._show_running()

    def _waits(self, page: Gtk.Widget) -> bool:
        """Whether a control on ``page`` still shows what the user chose, not yet what is."""
        return any(each.at is not None and each.at.is_ancestor(page) for each in self._running)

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
        """Run a privileged backend call for the control ``at``, show its outcome as a toast and refresh.
        The toast of a success offers to ``undo`` it, or to restart the hotspot if the change waits for
        that. ``on_failure`` gets a failure instead of the toast."""

        def done(result: Result) -> None:
            offer = self._offer("Restart Now", self.backend.restart, "Restarting…") if result.restart else None
            if result.ok and undo is not None:
                offer = self._offer("Undo", undo)
            if not result.ok and on_failure is not None:
                on_failure(result)
            elif result.message:
                self.toast(result.message, offer)
            if result.ok and on_success:
                on_success()

        self._act(at, work, done, doing, beside)

    def _offer(self, label: str, work: Callable[[], Result], doing: str = "") -> ToastButton:
        return ToastButton(label, lambda: self.run_privileged(None, work, doing=doing))

    # ── refresh ───────────────────────────────────────────────────────────────

    def _on_poll(self) -> bool:
        # Hidden in the tray, the status only feeds the tray icon: check less often.
        if self.get_visible() or time.monotonic() - self._last_refresh >= HIDDEN_POLL_INTERVAL:
            self.refresh()
        return True

    def _on_visible(self, *_: object) -> None:
        if self.get_visible():
            self.refresh()

    def _refresh_usage(self) -> None:
        now = time.monotonic()
        wanted = self.get_visible() or self._known.macs is None  # which starts with the devices in it
        if wanted and now - self._usage_read >= USAGE_INTERVAL:
            self._usage_read = now
            self.run_async(self.backend.usage, self._on_usage, _no_document)

    def refresh(self) -> None:
        self._refresh_usage()
        self._status.refresh()

    def refresh_now(self) -> None:
        """After a change: read the status again, also if one is on its way."""
        self._status.refresh_now()

    def _read_status(self) -> None:
        self._last_refresh = time.monotonic()
        self.run_async(self.backend.status, self._status_arrived, _no_document)

    def _status_arrived(self, data: Optional[Status]) -> None:
        if self._status.arrived():
            self._on_status(data)

    def _on_usage(self, usage: Optional[UsageDays]) -> None:
        self.usage = usage if usage is not None else self.usage
        self.usage_page.failed = usage is None
        self.usage_page.update(self.data, self.detect)

    def _on_status(self, data: Optional[Status]) -> None:
        self.data = data
        self.speeds.add(data, time.clock_gettime(time.CLOCK_BOOTTIME))  # it also runs during suspend
        self._settle()
        for page in self.pages:
            if not self._waits(page.widget):
                page.update(self.data, self.detect)
        self._offer_guide()
        self._give_news(data)
        self._after_update()

    def _after_update(self) -> None:
        """This app is the old version until it is started again: at once where no one sees it, else when asked."""
        version = self.backend.updated_to
        if not version or self._restart is None:
            return
        hidden = not self.get_visible()
        if (hidden or self._restart_wanted) and not self.busy:
            restart, self._restart = self._restart, None  # once
            if restart(hidden):
                return
        self.update_notice.show(version, self._restart is not None, self._restart_wanted)

    def _on_restart(self) -> None:
        self._restart_wanted = True
        self._after_update()

    def _give_news(self, data: Optional[Status]) -> None:
        """Say what happened to the hotspot's devices since the last status."""
        new = self._new_devices(data)
        joined = [client for client in self._joins.joined(data, time.monotonic()) if client not in new]
        capped = self._caps.capped(data)
        total = self._total_cap.news(data)
        screen_times = self._screen_times.news(data)
        if self.news == "none" or data is None:
            return
        if new:
            first = new[0]["mac"]  # an id of their own: the next new device's news doesn't replace this
            self.tell(new_message(new), f"twinfi-new-{first}", first if len(new) == 1 else None)
        if joined and self.news == "all":
            self.tell(joined_message(joined), "twinfi-joined")
        if total:
            self.tell(total, "twinfi-total-cap")
        if capped:
            self.tell(capped_message(capped, data), "twinfi-capped")
        if screen_times:
            self.tell(". ".join(screen_times), "twinfi-screen-time")

    def _new_devices(self, data: Optional[Status]) -> List[ClientJson]:
        before = self._known.macs
        new = self._known.new(data, self.usage)
        macs = self._known.macs
        if macs is not None and macs != before:
            try:
                save_gui_prefs({**load_gui_prefs(), "known_devices": macs})
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Could not save the known devices: %s", exc
                )  # told again after the next start
        return new

    def _offer_guide(self) -> None:
        """Open the setup guide by itself, once, for someone who hasn't set up a hotspot."""
        if self.detect is None or not self.get_visible() or self.busy:
            return
        prefs = load_gui_prefs()
        if not wants_guide(self.data, prefs):
            return
        try:
            save_gui_prefs({**prefs, "guide_shown": True})
        except OSError:
            return  # it would open every time
        self.show_guide()

    def show_guide(self) -> None:
        if self.data is None:
            self.toast("Status unavailable: twinfi couldn't be run.")
        elif self.data["hotspot"]:
            self.toast("The hotspot is on already. Stop it to go through the setup again.")
        else:
            self.guide = Guide(self, self, self.data, self.detect)
            self.guide.present()

    def _on_detect(self, detect: Optional[Detect]) -> None:
        self.detect = detect
        self.settings_page.update_hardware(self.detect)
        self.hotspot_page.update(self.data, self.detect)
        self._offer_guide()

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

    def toast(self, message: str, button: Optional[ToastButton] = None) -> None:
        if not self.get_visible():
            # Hidden in the tray: a desktop notification instead of a toast.
            self._notify("twinfi", message)
            return
        toast = Adw.Toast.new(esc(message))
        toast.set_timeout(TOAST_SECONDS if button is None else TOAST_BUTTON_SECONDS)
        if button is not None:
            toast.set_button_label(button.label)
            toast.set_priority(Adw.ToastPriority.HIGH)  # now, not after the toasts still waiting
            # An action: the toast's own signal for it needs libadwaita 1.2.
            toast.set_action_name("win.toast-button")
            toast.set_action_target_value(GLib.Variant("i", len(self._toast_buttons)))
            self._toast_buttons.append(button.clicked)
        self.last_toast = toast
        self.toasts.add_toast(toast)

    def tell(self, message: str, notification_id: str, mac: Optional[str] = None) -> None:
        """News about devices the user didn't ask for: a toast if they're looking at the window, else a
        notification. One of the same ``notification_id`` replaces the last; a click opens the Devices
        tab, or the page of the device ``mac``."""
        if self.get_visible() and self.is_active():
            self.toast(message, ToastButton("Show", lambda: self.show_device(mac)) if mac is not None else None)
        else:
            self._notify(notification_id, message, "app.show-devices" if mac is None else f"app.show-device::{mac}")

    def _notify(self, notification_id: str, message: str, action: Optional[str] = None) -> None:
        notification = Gio.Notification.new("Hotspot")
        notification.set_body(message)
        if action:
            notification.set_default_action(action)
        app = self.get_application()
        if app is not None:
            app.send_notification(notification_id, notification)

    def show_page(self, name: str) -> None:
        self.stack.set_visible_child_name(name)

    def show_device(self, mac: str) -> None:
        self.show_page("clients")
        self.clients_page.open_device(mac)

    def report_problem(self) -> None:
        """Save what an issue about a problem needs, and offer to write one."""
        made: List[Result] = []

        def work() -> Result:
            made.append(self.backend.make_report())
            return made[-1]

        def saved(name: str) -> None:
            button = ToastButton("New Issue", lambda: open_address(self, new_issue_url(__version__)))
            self.toast(f"Saved {name}. Read it, then attach it to an issue.", button)

        def keep() -> None:
            name = f"twinfi-report-{datetime.now():%Y-%m-%d-%H%M%S}.txt"
            self.save_file(name, made[-1].stdout, private=True, saved=saved)

        self.run_privileged(None, work, keep)

    def save_file(
        self, name: str, text: str, private: bool = False, saved: Optional[Callable[[str], object]] = None
    ) -> None:
        """Ask where to save ``text``, suggesting ``name``, and save it there."""
        ask_where_to_save(self, name, lambda file: self.write_file(file, text, private, saved))

    def write_file(
        self, file: Gio.File, text: str, private: bool = False, saved: Optional[Callable[[str], object]] = None
    ) -> None:
        """Save ``text`` in ``file``; ``private``: only this user may read it. ``saved`` gets the file's
        name instead of the usual toast."""
        flags = Gio.FileCreateFlags.REPLACE_DESTINATION
        if private:
            flags |= Gio.FileCreateFlags.PRIVATE
        try:
            file.replace_contents(text.encode(), None, False, flags, None)
        except GLib.Error as exc:
            self.toast(f"Could not save the file: {exc.message}")
            return
        name = file.get_basename() or "the file"
        if saved is not None:
            saved(name)
        else:
            self.toast(f"Saved {name}.")

    def open_file(self, chosen: Callable[[str], object]) -> None:
        """Ask for a file, and call ``chosen`` with the text in it."""
        ask_what_to_open(self, lambda file: self.read_file(file, chosen))

    def read_file(self, file: Gio.File, chosen: Callable[[str], object]) -> None:
        try:
            text = file.load_contents(None)[1].decode()
        except GLib.Error as exc:
            self.toast(f"Could not read the file: {exc.message}")
            return
        except UnicodeDecodeError:
            self.toast("That isn't a text file.")
            return
        chosen(text)

    def add_vpn(self, added: Callable[[str], object]) -> None:
        ask_what_to_open(self, lambda file: self._ask_about_vpn(file, added))

    def _ask_about_vpn(self, file: Gio.File, added: Callable[[str], object]) -> None:
        try:
            vpn = vpnfile.read(file)
        except UsageError as exc:
            vpnfile.RefusedDialog(self, exc).present()
            return

        def add(
            name: str,
            text: str,
            attempt: Connecting,
            close: Callable[[], object],
            failed: Callable[[Result], object],
        ) -> None:
            def done() -> None:
                attempt.ended()
                close()
                added(name)

            def tell(result: Result) -> None:
                attempt.ended(result.message)
                if dialog.dialog.closed:
                    self.toast(result.message)
                failed(result)

            backend = self.backend
            self.run_privileged(
                None,
                lambda: backend.import_vpn(name, text, self._on_main_loop(attempt.heard)),
                done,
                undo=lambda: backend.delete_vpn(name),
                on_failure=tell,
                beside=True,
            )

        dialog = vpnfile.VpnFileDialog(self, vpn, name_for(file.get_basename() or ""), add)
        dialog.present()

    @staticmethod
    def _on_main_loop(heard: Callable[[str], object]) -> Callable[[str], object]:
        """``heard``, to be called from another thread."""

        def deliver(line: str) -> bool:
            heard(line)
            return False

        return lambda line: GLib.idle_add(deliver, line)

    def connect_vpn(self, name: str, attempt: Connecting) -> None:
        def failed(result: Result) -> None:
            attempt.ended(result.message)
            if not attempt.cancelled:
                self.toast(result.message, ToastButton("Show Log", lambda: self.show_log(name, attempt)))

        self.run_privileged(
            None,
            lambda: self.backend.connect_vpn(name, self._on_main_loop(attempt.heard)),
            attempt.ended,
            on_failure=failed,
            beside=True,
        )

    def show_log(self, name: str, attempt: Connecting) -> None:
        LogDialog(self, name, attempt).present()

    def show_join(self, join: Join, title: str, note: str = "") -> None:
        ShareDialog(self, join, title, note).present()

    def show_phone_page(self, phones: PhoneJson) -> None:
        PhoneDialog(self, phones).present()

    def share(self, at: Optional[Gtk.Widget] = None) -> None:
        """Show the share dialog; reading the saved password needs authentication."""

        def done(result: Result) -> None:
            if not result.ok:
                self.toast(result.message)
                return
            config = result.config
            settings = config.get("settings") if config else None
            # "join": the running network's details (the profile may have changed since it
            # started); an older CLI sends only the profile's.
            join = config.get("join") if config else None
            password: Optional[str]
            if join:
                ssid, password, hidden = join["ssid"], join["password"], join["hidden"]
            else:
                ssid = (settings.get("ssid") if settings else None) or ""
                password = config.get("password") if config else None
                hidden = bool(settings and settings.get("hidden"))
            if not password:
                self.toast("No password is set yet; start the hotspot once to generate one.")
                return
            note = "This is the running network. Your saved changes apply when you next start the hotspot."
            details: Join = {"ssid": ssid, "password": password, "hidden": hidden}
            self.show_join(details, "Share hotspot", note if join and join.get("restart_needed") else "")

        self._act(at, self.backend.secrets, done)


def _no_document(_exc: Exception) -> None:
    """A status or detect run that raised: as if the command had failed."""
    return None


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
