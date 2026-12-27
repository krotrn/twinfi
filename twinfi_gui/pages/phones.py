"""The page phones control the hotspot with: its switch, which phones may open it, its address."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from gi.repository import Adw, Gtk

from twinfi_cli.schema import PhoneJson, Status

from ..backend import Result
from ..compat import button_row, describe, esc, switch_row
from ..helpers import Choices, device_title, phone_options
from ..protocols import Window


class PhonesPage:
    """The groups on the Settings page about control from a phone."""

    def __init__(self, window: Window):
        self.window = window
        self._data: Optional[Status] = None
        self._now: Optional[PhoneJson] = None
        self._updating = False
        self.options: Optional[Choices] = None
        self.rows: Dict[str, Tuple[Adw.ActionRow, Gtk.Button]] = {}
        self.note = Adw.ActionRow(title="Phones can't open it now", visible=False)
        self.note.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        self.row, self.switch = switch_row("Control from a phone")
        self.switch.connect("notify::active", lambda *_: self._switched())
        self.code_row, self.code = button_row("Open It on Your Phone", self._show, subtitle="Its address and QR code")
        self.password_row, self.password = button_row(
            "New Password", self._new_password, subtitle="Phones have to log in again"
        )
        page = Adw.PreferencesGroup(
            title="Control from a phone",
            description="A page on this computer where your phone sees who is connected, pauses and blocks devices, "
            "and shows guests how to join. Only phones on the hotspot that you allow can open it, with a password.",
        )
        for row in (self.note, self.row, self.code_row, self.password_row):
            page.add(row)
        self._model = Gtk.StringList()
        self.choice = Adw.ComboRow(title="Phone", model=self._model)
        self.add = Gtk.Button(label="Allow", valign=Gtk.Align.CENTER)
        self.add.connect("clicked", lambda *_: self._allow())
        self.choice.add_suffix(self.add)
        self.choice.connect("notify::selected", lambda *_: self._offer())
        self.allowed = Adw.PreferencesGroup(
            title="Allowed phones", description="To add one, connect it to the hotspot first."
        )
        self.allowed.add(self.choice)
        self.groups: List[Adw.PreferencesGroup] = [page, self.allowed]
        self._present()

    def show(self, data: Status) -> None:
        self._data = data
        self._present()
        if self.allowed.get_mapped():
            self.load()  # it comes up a moment after it is turned on, and moves with the hotspot

    def load(self) -> None:
        """Read how it is now."""

        def done(now: Optional[PhoneJson]) -> None:
            self._now = now
            self._present()

        self.window.run_async(self.window.backend.phones, done, lambda _exc: None)

    def _present(self) -> None:
        now, data = self._now, self._data
        devices = now["devices"] if now else []
        self._updating = True
        try:
            self.switch.set_active(bool(now and now["on"]))
        finally:
            self._updating = False
        for row in (self.row, self.password_row):
            row.set_visible(bool(devices))
        self.code_row.set_visible(bool(now and now["on"]))
        self.note.set_visible(bool(now and now["on"] and now["problem"]))
        self.note.set_subtitle(esc(now["problem"] or "") if now else "")
        for gone in [mac for mac in self.rows if mac not in devices]:
            self.allowed.remove(self.rows.pop(gone)[0])
        for mac in devices:
            if mac not in self.rows:
                self._add_row(mac)
            title = device_title(mac, data) if data else mac
            row, button = self.rows[mac]
            row.set_title(esc(title))
            row.set_subtitle(mac if title != mac else "")
            describe(button, f"Don't let {title} control the hotspot")
        options = phone_options(data, devices) if data else None
        if list(options or []) != list(self.options or []):
            chosen = self._chosen()
            self.options = options
            self._model.splice(0, self._model.get_n_items(), options.labels if options else [])
            if options is not None:
                self.choice.set_selected(options.index(chosen))
        self._offer()
        self.choice.set_sensitive(options is not None and now is not None)
        self.choice.set_subtitle("" if options else "No other device is connected or has a name")

    def _add_row(self, mac: str) -> None:
        button = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._change(button, lambda: self.window.backend.forbid_phone(mac)))
        row = Adw.ActionRow()
        row.add_suffix(button)
        self.rows[mac] = row, button
        self.allowed.add(row)

    def _chosen(self) -> str:
        """The device to allow; "" if none is chosen."""
        return self.options.at(self.choice.get_selected()).value if self.options else ""

    def _offer(self) -> None:
        self.add.set_sensitive(bool(self._chosen()))

    def _allow(self) -> None:
        mac = self._chosen()
        if mac:
            self._change(self.add, lambda: self.window.backend.allow_phone(mac), show=True)

    def _switched(self) -> None:
        if not self._updating:
            backend = self.window.backend
            self._change(self.switch, backend.turn_on_phones if self.switch.get_active() else backend.turn_off_phones)

    def _new_password(self) -> None:
        self._change(self.password, self.window.backend.new_phone_password, show=True)

    def _show(self) -> None:
        if self._now is not None:
            self.window.show_phone_page(self._now)

    def _change(self, at: Gtk.Widget, act: Callable[[], Result], show: bool = False) -> None:
        """Run ``act``; ``show``: then the address, with the password if it is new."""
        results: List[Result] = []

        def work() -> Result:
            results.append(act())
            return results[-1]

        def done() -> None:
            made = results[-1].phones
            if made is None:
                self.load()
                return
            self._now = {**made, "password": None}  # shown with the next status
            if show or made["password"]:
                self.window.show_phone_page(made)

        self.window.run_privileged(at, work, done)
