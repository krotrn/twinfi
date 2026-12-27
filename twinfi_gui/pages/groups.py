"""Groups of devices: making one, choosing its devices, and the limits they share."""

from __future__ import annotations

from typing import Callable, Dict, List, Mapping, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.schema import DeviceGroup, Status

from ..backend import TwinfiBackend
from ..compat import EntryField, describe, esc
from ..helpers import Choice, Choices, device_groups, device_title, group_internet, group_newcomers, sites_problem
from ..protocols import Window
from .internet import Action, Calls, InternetSettings, Shown
from .sites import SiteCalls, SiteList

CALLS = Calls(
    TwinfiBackend.pause_group,
    TwinfiBackend.resume_group,
    TwinfiBackend.group_screen_time,
    TwinfiBackend.group_downtime,
)


class GroupsPage:
    """The groups on the Settings page about groups of devices; one is shown at a time."""

    def __init__(self, window: Window):
        self.window = window
        self.name = ""  # the group shown
        self._last = ""  # and the one when it was last looked at
        self._names: List[str] = []
        self._updating = False
        self._made: Optional[str] = None  # to show once the status has it
        self._confirm = False  # a second click deletes the group
        self._build_choice()
        self._build_devices()
        self.internet = InternetSettings(window, self._act, CALLS)
        self.sites = SiteList(window, "Blocked sites", "For the devices of this group.", self._site_calls)
        self.delete = Gtk.Button(label="Delete", valign=Gtk.Align.CENTER)
        self.delete.add_css_class("destructive-action")
        self.delete.connect("clicked", lambda *_: self._delete())
        delete_row = Adw.ActionRow(title="Delete this group", subtitle="Its limits then don't hold for its devices")
        delete_row.add_suffix(self.delete)
        deleting = Adw.PreferencesGroup()
        deleting.add(delete_row)
        self.of_group = (self.devices, self.internet.group, self.sites.group, deleting)
        self.groups: List[Adw.PreferencesGroup] = [self.form, *self.of_group]

    def _build_choice(self) -> None:
        self.form = Adw.PreferencesGroup(
            title="Groups",
            description="Set a pause, downtime, screen time and blocked sites once for several devices, such as "
            "those of your kids. A device's own downtime and screen time go before its group's.",
        )
        self._model = Gtk.StringList()
        self.choice = Adw.ComboRow(title="Group")
        self.choice.set_model(self._model)
        self.choice.connect("notify::selected", lambda *_: self._chosen())
        self.new_name = EntryField("Name of a new group, such as Kids")
        self.create = Gtk.Button(label="Create", valign=Gtk.Align.CENTER, sensitive=False)
        self.create.connect("clicked", lambda *_: self._create())
        self.new_name.add_suffix(self.create)
        self.new_name.on_change(lambda: self.create.set_sensitive(bool(self.new_name.get_text().strip())))
        self.new_name.on_activate(self._create)
        self.form.add(self.choice)
        self.form.add(self.new_name.widget)

    def _build_devices(self) -> None:
        self.devices = Adw.PreferencesGroup(title="Devices")
        self.newcomers = Choices([Choice("", "")])
        self._newcomers_model = Gtk.StringList()
        self.newcomer = Adw.ComboRow(title="Add a device")
        self.newcomer.set_model(self._newcomers_model)
        self.add = Gtk.Button(label="Add", valign=Gtk.Align.CENTER)
        self.add.connect("clicked", lambda *_: self._add())
        self.newcomer.add_suffix(self.add)
        self.nobody = Adw.ActionRow(title="No other device to add", subtitle="Connected and named devices are offered")
        self.devices.add(self.newcomer)
        self.devices.add(self.nobody)
        self.rows: Dict[str, Adw.ActionRow] = {}
        self.removes: Dict[str, Gtk.Button] = {}

    # ── showing ───────────────────────────────────────────────────────────────

    def show(self, data: Status) -> None:
        known = device_groups(data)
        self.form.set_sensitive(known is not None)
        found = known or {}
        if self._made in found:
            self.name, self._made = self._made or "", None
        elif self.name not in found:
            self.name = next(iter(found), "")
        self._show_choice(list(found))
        for each in self.of_group:
            each.set_visible(bool(found))
        if found:
            self._show_group(found[self.name], data)

    def _show_choice(self, names: List[str]) -> None:
        self._updating = True
        try:
            if names != self._names:
                self._names = names
                self._model.splice(0, self._model.get_n_items(), names)
            if self.name in names:
                self.choice.set_selected(names.index(self.name))
        finally:
            self._updating = False
        self.choice.set_visible(bool(names))

    def _show_group(self, group: DeviceGroup, data: Status) -> None:
        start, self._last = self.name != self._last, self.name
        if start:
            self._disarm()
        self.devices.set_title(esc(f"Devices in {self.name}"))
        self._show_devices({mac: device_title(mac, data) for mac in group["devices"]})
        self._show_newcomers(group_newcomers(data, self.name))
        self.internet.show(Shown(*group_internet(group)), start)
        self.sites.group.set_visible(sites_problem(data) is None)
        self.sites.show(group["blocked_sites"] or [], start)

    def _show_devices(self, titles: Mapping[str, str]) -> None:
        for gone in [mac for mac in self.rows if mac not in titles]:
            self.devices.remove(self.rows.pop(gone))
            del self.removes[gone]
        for mac, title in titles.items():
            if mac not in self.rows:
                self._add_row(mac)
            self.rows[mac].set_title(esc(title))
            self.rows[mac].set_subtitle(mac if title != mac else "")
            describe(self.removes[mac], f"Take {title} out of the group")

    def _add_row(self, mac: str) -> None:
        button = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        button.connect(
            "clicked",
            lambda *_: self._act(
                button, lambda b, name: b.remove_from_group(name, mac), undo=lambda b, name: b.add_to_group(name, mac)
            ),
        )
        row = Adw.ActionRow()
        row.add_suffix(button)
        self.rows[mac], self.removes[mac] = row, button
        self.devices.add(row)

    def _show_newcomers(self, titles: Mapping[str, str]) -> None:
        self.newcomer.set_visible(bool(titles))
        self.nobody.set_visible(not titles and not self.rows)
        choices = Choices([Choice(mac, title) for mac, title in titles.items()] or [Choice("", "")])
        if (choices.values, choices.labels) == (self.newcomers.values, self.newcomers.labels):
            return
        chosen = self.newcomers.at(self.newcomer.get_selected()).value
        self.newcomers = choices
        self._newcomers_model.splice(0, self._newcomers_model.get_n_items(), choices.labels)
        self.newcomer.set_selected(choices.index(chosen))

    # ── changing ──────────────────────────────────────────────────────────────

    def _chosen(self) -> None:
        index, data = self.choice.get_selected(), self.window.data
        if self._updating or data is None or index >= len(self._names):
            return
        self.name = self._names[index]
        self.show(data)

    def _create(self) -> None:
        name = self.new_name.get_text().strip()
        if not name:
            return

        def done() -> None:
            self._made = name
            self.new_name.set_text("")

        self.window.run_privileged(self.create, lambda: self.window.backend.create_group(name), done)

    def _add(self) -> None:
        mac = self.newcomers.at(self.newcomer.get_selected()).value
        if mac:
            self._act(self.add, lambda b, name: b.add_to_group(name, mac))

    def _disarm(self) -> None:
        self._confirm = False
        self.delete.set_label("Delete")

    def _delete(self) -> None:
        if not self._confirm:  # every device's limits go: ask for a second click
            self._confirm = True
            self.delete.set_label("Confirm Delete")
            return
        self._disarm()
        self._act(self.delete, lambda b, name: b.delete_group(name))

    def _site_calls(self) -> SiteCalls:
        backend, name = self.window.backend, self.name
        return SiteCalls(
            lambda sites: backend.block_group_sites(name, sites), lambda site: backend.unblock_group_site(name, site)
        )

    def _act(
        self, at: Gtk.Widget, call: Action, done: Optional[Callable[[], object]] = None, undo: Optional[Action] = None
    ) -> None:
        backend, name = self.window.backend, self.name
        self.window.run_privileged(
            at, lambda: call(backend, name), done, undo=(lambda: undo(backend, name)) if undo is not None else None
        )
