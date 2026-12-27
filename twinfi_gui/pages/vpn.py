"""The VPN that devices go through: its switch, which VPN, and which devices."""

from __future__ import annotations

import time
from typing import Callable, Dict, List, Mapping, Optional

from gi.repository import Adw, GLib, Gtk

from twinfi_cli.schema import Status

from ..backend import Result
from ..compat import button_row, describe, esc, switch_row
from ..connecting import Connecting
from ..helpers import (
    Choice,
    Choices,
    FileState,
    device_title,
    other_profile_runs,
    vpn_files,
    vpn_newcomers,
    vpn_options,
    vpn_problem,
    vpn_state,
)
from ..protocols import Window


class FileRow:
    """A VPN added from a file: how it is, connecting it, and deleting it with a second click."""

    def __init__(
        self,
        name: str,
        switch: Callable[[str, bool], object],
        delete: Callable[[str], object],
        show_log: Callable[[str], object],
    ):
        self.name, self._up, self._delete = name, False, delete
        self.log = Gtk.Button(label="Show Log", valign=Gtk.Align.CENTER)
        self.log.connect("clicked", lambda *_: show_log(name))
        describe(self.log, f"Show what happens while {name} is connected")
        self.cancel = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER)
        self.cancel.connect("clicked", lambda *_: switch(name, False))
        describe(self.cancel, f"Stop connecting {name}")
        self.switch = Gtk.Button(valign=Gtk.Align.CENTER)
        self.switch.connect("clicked", lambda *_: switch(name, not self._up))
        self.stop = Gtk.Button(label="Stop Trying", valign=Gtk.Align.CENTER)
        self.stop.connect("clicked", lambda *_: switch(name, False))
        describe(self.stop, f"Stop trying to connect {name}")
        self.delete = Gtk.Button(valign=Gtk.Align.CENTER)
        self.delete.connect("clicked", lambda *_: self._clicked())
        self.row = Adw.ActionRow(title=esc(name))
        for button in (self.log, self.cancel, self.stop, self.switch, self.delete):
            self.row.add_suffix(button)
        self._ask(False)

    def show(self, state: FileState, attempt: Optional[Connecting]) -> None:
        """``attempt``: the app's own to connect it, if there was one."""
        self._up = state.up
        about, trying = state.about, state.connecting
        if attempt is not None and not attempt.over:
            about, trying = attempt.about(time.monotonic()), True
        elif attempt is not None and attempt.error and not state.up and not trying:
            about = f"{attempt.error} {about}"
        self.row.set_subtitle(esc(about))
        self.log.set_visible(attempt is not None and (not attempt.over or bool(attempt.error)))
        if state.waits and not trying:  # there are three more
            self.log.set_icon_name("text-x-generic-symbolic")
        else:
            self.log.set_label("Show Log")
        self.cancel.set_visible(trying)
        self.cancel.set_sensitive(attempt is None or attempt.over or (attempt.begun and not attempt.cancelled))
        self.stop.set_visible(state.waits and not trying)
        self.switch.set_visible(not trying)
        self.delete.set_visible(not trying)
        self.switch.set_label("Disconnect" if state.up else "Connect")
        describe(self.switch, f"{'Disconnect' if state.up else 'Connect'} {self.name}")

    def button(self, on: bool) -> Gtk.Button:
        """The one to connect (``on``) or disconnect it."""
        return self.switch if on or self._up else self.stop

    def _ask(self, sure: bool) -> None:
        self._asked = sure
        if sure:
            self.delete.set_label("Confirm Delete")
            self.delete.add_css_class("destructive-action")
        else:
            self.delete.set_icon_name("user-trash-symbolic")
            self.delete.remove_css_class("destructive-action")
        describe(self.delete, f"{'Really delete' if sure else 'Delete'} {self.name}")

    def _clicked(self) -> None:
        if self._asked:
            self._delete(self.name)
        self._ask(not self._asked)


class VpnPage:
    """The groups on the Settings page about the VPN."""

    def __init__(self, window: Window):
        self.window = window
        self._updating = False
        self.note = Adw.ActionRow(visible=False)
        self.note_icon = Gtk.Image()
        self.note.add_prefix(self.note_icon)
        self.form = Adw.PreferencesGroup(
            title="VPN",
            description="Send devices through a VPN this computer is connected to. While the VPN is down they have "
            "no internet, so nothing gets past it. Connect the VPN with its own program, or add its file below.",
        )
        self.row, self.switch = switch_row("Send devices through a VPN")
        self.switch.connect("notify::active", lambda *_: self._switched())
        self.options = vpn_options(None)
        self._model = Gtk.StringList.new(self.options.labels)
        self.choice = Adw.ComboRow(title="Which VPN")
        self.choice.set_model(self._model)
        self.choice.connect("notify::selected", lambda *_: self._chosen())
        for row in (self.note, self.row, self.choice):
            self.form.add(row)
        self._build_devices()
        self._build_files()
        self.groups: List[Adw.PreferencesGroup] = [self.form, self.devices, self.files]

    def _build_devices(self) -> None:
        self.devices = Adw.PreferencesGroup(title="Devices")
        self.newcomers = Choices([Choice("", "")])
        self._newcomers_model = Gtk.StringList()
        self.newcomer = Adw.ComboRow()
        self.newcomer.set_model(self._newcomers_model)
        self.add = Gtk.Button(valign=Gtk.Align.CENTER)
        self.add.connect("clicked", lambda *_: self._add())
        self.newcomer.add_suffix(self.add)
        self.all_row, self.all = button_row("Send Every Device", self._send_all, subtitle="All of them, guests too")
        self.devices.add(self.newcomer)
        self.devices.add(self.all_row)
        self.rows: Dict[str, Adw.ActionRow] = {}
        self.removes: Dict[str, Gtk.Button] = {}

    def _build_files(self) -> None:
        self.files = Adw.PreferencesGroup(
            title="VPNs from a file",
            description="Your VPN gives you a file for OpenVPN (.ovpn) or WireGuard (.conf). One at a time is "
            "connected, for this computer too, and again when it drops while the hotspot runs.",
        )
        file_row, self.add_file = button_row(
            "Add a VPN File…", lambda: self.window.add_vpn(self._pick), subtitle="An .ovpn or .conf file"
        )
        self.files.add(file_row)
        self.file_rows: Dict[str, FileRow] = {}
        self._states: Mapping[str, FileState] = {}
        self.attempts: Dict[str, Connecting] = {}  # the last to connect each, in this app
        self._wish = ""  # the VPN just added, to be used once devices are sent through one

    # ── showing ───────────────────────────────────────────────────────────────

    def show(self, data: Status) -> None:
        locked, vpn = other_profile_runs(data), data["vpn"]
        problem = vpn_problem(data)
        self.note.set_visible(problem is not None)
        if problem is not None:
            self.note.set_title(problem.title)
            self.note_icon.set_from_icon_name(f"dialog-{'warning' if problem.certain else 'information'}-symbolic")
            self.note.set_subtitle(esc(problem.about))
        self._updating = True
        try:
            self.switch.set_active(vpn is not None and not locked)
            self._show_options(data)
        finally:
            self._updating = False
        self.row.set_subtitle(esc(vpn_state(data)))
        for widget in (self.row, self.choice):
            widget.set_sensitive(not locked)
        self.devices.set_visible(vpn is not None and not locked)
        if vpn is not None:
            self._show_devices({mac: device_title(mac, data) for mac in vpn["devices"] or []})
            self._show_newcomers(vpn_newcomers(data), everyone=vpn["devices"] is None)
        self._show_files(vpn_files(data))

    def _show_files(self, files: Mapping[str, FileState]) -> None:
        self._states = files
        for gone in [name for name in self.file_rows if name not in files]:
            self.attempts.pop(gone, None)
            self.files.remove(self.file_rows.pop(gone).row)
        for name, state in files.items():
            if name not in self.file_rows:
                self.file_rows[name] = FileRow(name, self._switch_file, self._delete_file, self._show_log)
                self.files.add(self.file_rows[name].row)
            attempt = self.attempts.get(name)
            if state.up and attempt is not None and attempt.over:
                del self.attempts[name]  # what went wrong before doesn't matter now
            self.file_rows[name].show(state, self.attempts.get(name))

    def _show_options(self, data: Status) -> None:
        """The VPNs there are; without one in use, what was picked for when it is turned on stays."""
        options, vpn = vpn_options(data), data["vpn"]
        if self._wish in options.values:
            picked, self._wish = self._wish, ""
        else:
            picked = self._picked()
        picked = vpn["setting"] if vpn is not None else picked
        if (options.values, options.labels) != (self.options.values, self.options.labels):
            self.options = options
            self._model.splice(0, self._model.get_n_items(), options.labels)
        self.choice.set_selected(options.index(picked))

    def _show_devices(self, titles: Mapping[str, str]) -> None:
        for gone in [mac for mac in self.rows if mac not in titles]:
            self.devices.remove(self.rows.pop(gone))
            del self.removes[gone]
        for mac, title in titles.items():
            if mac not in self.rows:
                self._add_row(mac)
            self.rows[mac].set_title(esc(title))
            self.rows[mac].set_subtitle(mac if title != mac else "")
            describe(self.removes[mac], f"Let {title} past the VPN")

    def _add_row(self, mac: str) -> None:
        button = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._run(button, lambda: self.window.backend.remove_from_vpn(mac)))
        row = Adw.ActionRow()
        row.add_suffix(button)
        self.rows[mac], self.removes[mac] = row, button
        self.devices.add(row)

    def _show_newcomers(self, titles: Mapping[str, str], everyone: bool) -> None:
        self.devices.set_description(
            "Set for every device, guests too."
            if everyone
            else "Set for only these. A device that changes its Wi-Fi (MAC) address goes past it, so turn "
            "private addresses off on it. On the guest network they have no internet."
        )
        self.newcomer.set_title("Send only one device" if everyone else "Add a device")
        self.add.set_label("Send Only This" if everyone else "Add")
        self.newcomer.set_visible(bool(titles))
        self.all_row.set_visible(not everyone)
        choices = Choices([Choice(mac, title) for mac, title in titles.items()] or [Choice("", "")])
        if (choices.values, choices.labels) == (self.newcomers.values, self.newcomers.labels):
            return
        chosen = self.newcomers.at(self.newcomer.get_selected()).value
        self.newcomers = choices
        self._newcomers_model.splice(0, self._newcomers_model.get_n_items(), choices.labels)
        self.newcomer.set_selected(choices.index(chosen))

    # ── changing ──────────────────────────────────────────────────────────────

    def _picked(self) -> str:
        return self.options.at(self.choice.get_selected()).value

    def _switched(self) -> None:
        if self._updating:
            return
        backend, name = self.window.backend, self._picked()
        self._run(
            self.switch, (lambda: backend.turn_on_vpn(name, None)) if self.switch.get_active() else backend.turn_off_vpn
        )

    def _chosen(self) -> None:
        data = self.window.data
        if self._updating or data is None or data["vpn"] is None:
            return  # used once it is turned on
        name, devices = self._picked(), data["vpn"]["devices"]
        self._run(self.choice, lambda: self.window.backend.turn_on_vpn(name, devices))

    def _add(self) -> None:
        mac, data = self.newcomers.at(self.newcomer.get_selected()).value, self.window.data
        if not mac or data is None or data["vpn"] is None:
            return
        backend = self.window.backend
        only = data["vpn"]["devices"] is None
        self._run(self.add, lambda: backend.send_only_through_vpn(mac) if only else backend.add_to_vpn(mac))

    def _send_all(self) -> None:
        self._run(self.all, self.window.backend.send_all_through_vpn)

    def _pick(self, name: str) -> None:
        self._wish = name

    def _switch_file(self, name: str, on: bool) -> None:
        attempt = self.attempts.get(name)
        if on:
            self._connect(name)
        elif attempt is not None and not attempt.over:
            self._cancel(name, attempt)
        else:
            row, backend = self.file_rows[name], self.window.backend
            at = row.cancel if self._states[name].connecting else row.button(False)
            self._run(at, lambda: backend.disconnect_vpn(name))

    def _connect(self, name: str) -> None:
        attempt = self.attempts[name] = Connecting(time.monotonic())
        self._show_attempt(name, attempt)
        GLib.timeout_add(500, self._show_attempt, name, attempt)
        self.window.connect_vpn(name, attempt)

    def _show_attempt(self, name: str, attempt: Connecting) -> bool:
        """While it goes on; how it ended is shown with the next status."""
        if self.attempts.get(name) is not attempt or name not in self.file_rows:
            return False
        if attempt.over:
            return False
        self.file_rows[name].show(self._states[name], attempt)
        return True

    def _cancel(self, name: str, attempt: Connecting) -> None:
        attempt.cancelled = True
        self._show_attempt(name, attempt)

        def failed(result: Result) -> None:
            attempt.cancelled = False
            self.window.toast(result.message)

        backend = self.window.backend
        self.window.run_privileged(None, lambda: backend.disconnect_vpn(name), on_failure=failed, beside=True)

    def _show_log(self, name: str) -> None:
        if name in self.attempts:
            self.window.show_log(name, self.attempts[name])

    def _delete_file(self, name: str) -> None:
        self._run(self.file_rows[name].delete, lambda: self.window.backend.delete_vpn(name))

    def _run(self, at: Gtk.Widget, act: Callable[[], Result]) -> None:
        self.window.run_privileged(at, act)
