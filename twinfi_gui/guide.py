"""The setup guide: check the Wi-Fi card, choose a name and password, start, and show how to join."""

from __future__ import annotations

from typing import Callable, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.config import validate
from twinfi_cli.schema import Detect, Status

from .backend import Result
from .compat import Dialog, EntryField, Spinner, switch_row
from .helpers import DEFAULT_SSID, guide_card, guide_problem
from .protocols import Window
from .share import join_box


def _step(*children: Gtk.Widget) -> Gtk.Box:
    box = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=18,
        margin_top=12,
        margin_bottom=24,
        margin_start=24,
        margin_end=24,
        valign=Gtk.Align.CENTER,
    )
    for child in children:
        box.append(child)
    return box


def _label(text: str, *styles: str) -> Gtk.Label:
    label = Gtk.Label(label=text, wrap=True, justify=Gtk.Justification.CENTER)
    for style in styles:
        label.add_css_class(style)
    return label


def _button(text: str, clicked: Callable[[], object], *styles: str) -> Gtk.Button:
    button = Gtk.Button(label=text, halign=Gtk.Align.CENTER)
    for style in ("pill", *styles):
        button.add_css_class(style)
    button.connect("clicked", lambda *_: clicked())
    return button


class Guide:
    """A dialog with one step at a time; closing it at any step leaves everything as it is."""

    def __init__(self, parent: Gtk.Window, window: Window, data: Status, detect: Optional[Detect]):
        self.window = window
        config = data["config"]
        self._hidden = config["hidden"]
        self._keep = config["ssid"] != DEFAULT_SSID or config["password_saved"]  # set up before: its password may stay
        # Its height is the highest step's: one that follows each step's grows too wide while it changes.
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_LEFT)
        self.card = guide_card(detect)
        self.stack.add_named(self._card_step(), "card")
        self.stack.add_named(self._network_step(config["ssid"]), "network")
        self.stack.add_named(self._starting_step(), "starting")
        self.dialog = Dialog(parent, "Set up your hotspot", self.stack, width=420, height=590)

    def present(self) -> None:
        self.dialog.present()
        self.next.grab_focus()

    # ── the steps ─────────────────────────────────────────────────────────────

    def _card_step(self) -> Gtk.Box:
        icon = Gtk.Image(icon_name=self.card.icon, pixel_size=64, halign=Gtk.Align.CENTER)
        icon.add_css_class("hero-icon")
        if self.card.can_host and not self.card.disconnects:
            icon.add_css_class("success")
        if self.card.can_host:
            self.next = _button("Continue", lambda: self._show("network"), "suggested-action")
        else:
            self.next = _button("Close", self._close)
        return _step(icon, _label(self.card.title, "title-2"), _label(self.card.text), self.next)

    def _network_step(self, ssid: str) -> Gtk.Box:
        self.ssid = EntryField("Network name")
        self.ssid.set_text(ssid)
        self.password = EntryField("New password (optional)" if self._keep else "Password")
        if not self._keep:
            self.password.set_text(validate.generate_password())
        group = Adw.PreferencesGroup()
        group.add(self.ssid.widget)
        group.add(self.password.widget)
        self.allow_row, self.allow = switch_row("Allow disconnecting Wi-Fi", "Your Wi-Fi drops while the hotspot runs")
        self.allow_row.set_visible(self.card.disconnects)
        group.add(self.allow_row)
        self.problem = _label("", "error")
        self.problem.set_visible(False)
        self.start = _button("Start Hotspot", self._start, "suggested-action")
        for field in (self.ssid, self.password):
            field.on_activate(self._start)
            field.on_change(lambda: self.problem.set_visible(False))
        about = "Devices see this name, and need the password to join."
        return _step(_label("Name your hotspot", "title-2"), _label(about), group, self.problem, self.start)

    def _starting_step(self) -> Gtk.Box:
        self.spinner = Spinner()
        self.spinner.widget.set_size_request(48, 48)
        self.spinner.widget.set_halign(Gtk.Align.CENTER)
        return _step(self.spinner.widget, _label("Starting the hotspot…", "title-2"), _label("This can take a minute."))

    def _joined_step(self, ssid: str, password: str) -> Gtk.Box:
        box = join_box(ssid, password, self._hidden)
        box.prepend(_label("Your hotspot is on", "title-2"))
        box.append(_button("Done", self._close, "suggested-action"))
        return box

    # ── going on ──────────────────────────────────────────────────────────────

    def _show(self, step: str) -> None:
        self.spinner.set_busy(step == "starting")
        self.stack.set_visible_child_name(step)

    def _close(self) -> None:
        self.dialog.close()

    def _fail(self, message: str) -> None:
        self.problem.set_label(message)
        self.problem.set_visible(True)
        self._show("network")

    def _start(self) -> None:
        ssid, password = self.ssid.get_text().strip(), self.password.get_text()
        problem = guide_problem(ssid, password, self._keep)
        if self.window.busy:
            problem = "Please wait for the current action to finish."
        if problem:
            self._fail(problem)
            return
        allow = self.card.disconnects and self.allow.get_active()
        self.problem.set_visible(False)
        self._show("starting")

        def started() -> None:
            if not self.stack.get_mapped():
                return  # closed meanwhile
            if not password:  # the saved one: showing it needs authentication
                self._close()
                self.window.share()
                return
            self.stack.add_named(self._joined_step(ssid, password), "joined")
            self._show("joined")

        def failed(result: Result) -> None:
            if self.stack.get_mapped():
                self._fail(result.message)
            else:
                self.window.toast(result.message)

        self.window.run_privileged(lambda: self.window.backend.start(allow, ssid, password), started, on_failure=failed)
