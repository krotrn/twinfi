"""The VPN that devices go through: its switch, which VPN, and which devices."""

from __future__ import annotations

from typing import Callable, Dict, List, Mapping

from gi.repository import Adw, Gtk

from twinfi_cli.schema import Status

from ..backend import Result
from ..compat import button_row, describe, esc, switch_row
from ..helpers import (
    Choice,
    Choices,
    device_title,
    other_profile_runs,
    vpn_newcomers,
    vpn_options,
    vpn_problem,
    vpn_state,
)
from ..protocols import Window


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
            "no internet, so nothing gets past it. Connect the VPN itself with its own program.",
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
        self.groups: List[Adw.PreferencesGroup] = [self.form, self.devices]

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

    def _show_options(self, data: Status) -> None:
        """The VPNs there are; without one in use, what was picked for when it is turned on stays."""
        options, vpn = vpn_options(data), data["vpn"]
        picked = vpn["setting"] if vpn is not None else self._picked()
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
        button.connect("clicked", lambda *_: self._run(lambda: self.window.backend.remove_from_vpn(mac)))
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
        self._run((lambda: backend.turn_on_vpn(name, None)) if self.switch.get_active() else backend.turn_off_vpn)

    def _chosen(self) -> None:
        data = self.window.data
        if self._updating or data is None or data["vpn"] is None:
            return  # used once it is turned on
        name, devices = self._picked(), data["vpn"]["devices"]
        self._run(lambda: self.window.backend.turn_on_vpn(name, devices))

    def _add(self) -> None:
        mac, data = self.newcomers.at(self.newcomer.get_selected()).value, self.window.data
        if not mac or data is None or data["vpn"] is None:
            return
        backend = self.window.backend
        only = data["vpn"]["devices"] is None
        self._run(lambda: backend.send_only_through_vpn(mac) if only else backend.add_to_vpn(mac))

    def _send_all(self) -> None:
        self._run(self.window.backend.send_all_through_vpn)

    def _run(self, act: Callable[[], Result]) -> None:
        self.window.run_privileged(act)
