"""One device: its connection in numbers, its data cap, name and limits, disconnecting and blocking."""

from __future__ import annotations

from datetime import date
from typing import Callable, List, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli import units
from twinfi_cli.schema import ClientJson, Status

from ..backend import Result, TwinfiBackend
from ..compat import EntryField
from ..helpers import (
    PASS_LENGTHS,
    Badge,
    StatTile,
    cap_usage,
    client_address,
    client_badges,
    client_title,
    device_cap_options,
    device_cap_value,
    device_caps,
    device_icon,
    device_limit,
    device_tiles,
    downtime_day_options,
    downtime_text,
    downtime_times,
    downtimes,
    guest_passes,
    internet,
    period_tiles,
    typed_limit,
)
from ..protocols import Window
from .widgets import Badges, CapCard, Setting, Tiles, back_button, back_on_keys

NO_LIMIT = "0"
Action = Callable[[TwinfiBackend, str], Result]  # on a device, by its MAC


class DevicePage:
    """Shown in the Devices tab in place of the list, from :meth:`open` until ``closed`` is called."""

    def __init__(self, window: Window, closed: Callable[[], object]):
        self.window = window
        self.close = closed
        self.mac = ""
        self._has_pass = False
        self._limit_before: Optional[int] = None  # its own limit (kbit/s) and cap (MB) as saved, for Undo
        self._cap_before: Optional[int] = None
        self._downtime_before: Optional[str] = None
        self._client: Optional[ClientJson] = None  # as last seen: it may leave while the page is open
        self.widget = Adw.PreferencesPage()
        self._build_header()
        self._build_numbers()
        self._build_settings()
        self._build_internet()
        self._build_actions()
        back_on_keys(self.widget, closed)

    def _build_header(self) -> None:
        self.back = back_button("Devices", self.close)
        self.icon = Gtk.Image(pixel_size=32, valign=Gtk.Align.CENTER)
        self.icon.add_css_class("device-icon")
        self.title = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.title.add_css_class("title-2")
        self.address = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True)
        for style in ("dim-label", "numeric"):
            self.address.add_css_class(style)
        self.badges = Badges()
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True, valign=Gtk.Align.CENTER)
        for w in (self.title, self.address, self.badges.widget):
            text.append(w)
        header = Gtk.Box(spacing=16)
        header.add_css_class("device-row")
        header.append(self.icon)
        header.append(text)
        group = Adw.PreferencesGroup()
        group.add(self.back)
        group.add(header)
        self.widget.add(group)

    def _build_numbers(self) -> None:
        """This connection, and how much of the data cap is used."""
        self.tiles = Tiles()
        group = Adw.PreferencesGroup()
        group.add(self.tiles.widget)
        self.widget.add(group)
        self.cap_use = CapCard()
        self.widget.add(self.cap_use.group)

        # Across connections, and hotspots.
        self.used_tiles = Tiles()
        used = Adw.PreferencesGroup(title="Data used")
        used.add(self.used_tiles.widget)
        self.widget.add(used)

    def _build_settings(self) -> None:
        """Its name, speed limit and data cap, each saved by its own button."""
        group = Adw.PreferencesGroup(title="Settings", description="Kept for the next time this device joins.")
        self.name = EntryField("Name")
        self.save_name = self._apply(self._rename)
        self.name.add_suffix(self.save_name)
        self.name_setting = Setting(self.save_name, lambda: self.name.get_text().strip(), self.name.set_text)
        self.name.on_change(self.name_setting.offer)
        self.name.on_activate(self._rename)

        self.rate = Gtk.SpinButton.new_with_range(0, 1000, 0.5)
        self.rate.set_digits(1)
        self.rate.set_valign(Gtk.Align.CENTER)
        self.apply_limit = self._apply(self._limit)
        self.limit_setting = Setting(
            self.apply_limit,
            lambda: typed_limit(self.rate.get_text(), self.rate.get_value()),
            lambda kbps: self.rate.set_value(int(kbps) / 1000),
        )
        self.rate.connect("changed", lambda *_: self.limit_setting.offer())
        self.limit_row = Adw.ActionRow(title="Speed limit", subtitle="In Mbit/s; 0 for none")

        self.cap_choices = device_cap_options(None, None)
        self._cap_model = Gtk.StringList.new(self.cap_choices.labels)
        self.cap = Gtk.DropDown(model=self._cap_model, valign=Gtk.Align.CENTER)
        self.apply_cap = self._apply(self._set_cap)
        self.cap_setting = Setting(self.apply_cap, self._chosen_cap, self._choose_cap)
        self.cap.connect("notify::selected", lambda *_: self.cap_setting.offer())
        self.cap_row = Adw.ActionRow(title="Data cap", subtitle="Slowed once it used this much")
        for row, field, button in (
            (self.limit_row, self.rate, self.apply_limit),
            (self.cap_row, self.cap, self.apply_cap),
        ):
            row.add_suffix(field)
            row.add_suffix(button)
        for each in (self.name.widget, self.limit_row, self.cap_row):
            group.add(each)
        self.widget.add(group)

    @staticmethod
    def _apply(clicked: Callable[[], object]) -> Gtk.Button:
        button = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER, sensitive=False)
        button.connect("clicked", lambda *_: clicked())
        return button

    def _build_internet(self) -> None:
        """Taking its internet now, or at set times."""
        self._paused = False
        self.pause = Gtk.Button(valign=Gtk.Align.CENTER)
        self.pause.connect("clicked", lambda *_: self._pause())
        self.pause_row = Adw.ActionRow(title="Pause internet")
        self.pause_row.add_suffix(self.pause)

        self.downtime = Adw.ExpanderRow(title="Downtime")
        self.down_from = EntryField("No internet from (HH:MM)")
        self.down_until = EntryField("Until (HH:MM)")
        self._down_days = downtime_day_options("daily")
        self._down_days_model = Gtk.StringList.new(self._down_days.labels)
        self.down_days = Adw.ComboRow(title="Days it begins")
        self.down_days.set_model(self._down_days_model)
        self.set_downtime = Gtk.Button(label="Set", valign=Gtk.Align.CENTER, sensitive=False)
        self.set_downtime.connect("clicked", lambda *_: self._set_downtime())
        self.remove_downtime = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        self.remove_downtime.connect("clicked", lambda *_: self._remove_downtime())
        self.downtime_setting = Setting(self.set_downtime, self._typed_downtime, self._write_downtime)
        for field in (self.down_from, self.down_until):
            field.on_change(self.downtime_setting.offer)
        self.down_days.connect("notify::selected", lambda *_: self.downtime_setting.offer())
        save = Adw.ActionRow(title="Every week, on the days chosen")
        save.add_suffix(self.remove_downtime)
        save.add_suffix(self.set_downtime)
        for row in (self.down_from.widget, self.down_until.widget, self.down_days, save):
            self.downtime.add_row(row)
        group = Adw.PreferencesGroup(title="Internet")
        group.add(self.pause_row)
        group.add(self.downtime)
        self.widget.add(group)

    def _build_actions(self) -> None:
        self.disconnect = Gtk.Button(label="Disconnect", valign=Gtk.Align.CENTER)
        self.disconnect.connect("clicked", lambda *_: self._act(lambda b, mac: b.disconnect(mac)))
        disconnect_row = Adw.ActionRow(title="Disconnect", subtitle="It can join again")
        disconnect_row.add_suffix(self.disconnect)
        self.block = Gtk.Button(label="Block", valign=Gtk.Align.CENTER)
        self.block.add_css_class("destructive-action")
        self.block.connect("clicked", lambda *_: self._block())
        self.block_row = Adw.ActionRow(title="Block")
        self.block_row.add_suffix(self.block)
        self.length = Gtk.DropDown(model=Gtk.StringList.new(PASS_LENGTHS.labels), valign=Gtk.Align.CENTER)
        self.length.set_selected(PASS_LENGTHS.index("3h"))
        self.guest = Gtk.Button(valign=Gtk.Align.CENTER)
        self.guest.connect("clicked", lambda *_: self._set_pass())
        self.guest_row = Adw.ActionRow(title="Guest pass")
        self.guest_row.add_suffix(self.length)
        self.guest_row.add_suffix(self.guest)
        group = Adw.PreferencesGroup(title="Access")
        group.add(self.guest_row)
        group.add(disconnect_row)
        group.add(self.block_row)
        self.widget.add(group)

    # ── showing a device ──────────────────────────────────────────────────────

    def open(self, client: ClientJson, data: Status) -> None:
        self.mac, self._client = client["mac"], client
        self._show(client, data, connected=True, start=True)
        self.back.grab_focus()

    def update(self, data: Optional[Status]) -> None:
        """Follow the device, also after it left; back to the list once the hotspot is off."""
        if self._client is None:
            return
        if data is None:
            return  # not known now: the next look may tell
        if data["hotspot"] is None:
            self.close()
            return
        now = next((client for client in data["clients"] if client["mac"] == self.mac), None)
        self._client = now or self._client
        self._show(self._client, data, connected=now is not None, start=False)

    def _show(self, client: ClientJson, data: Status, connected: bool, start: bool) -> None:
        caps = device_caps(data)
        own_cap = caps.get(self.mac) if caps else None
        config = data["config"]
        if start:
            self.downtime.set_expanded(False)
        limit = device_limit(data, client, connected)
        if not connected:  # what it used and its limits were as of then; the limit may have changed since
            client = {**client, "limit_kbps": limit, "capped": False, "cap_bytes": None, "paused": False}
        self.icon.set_from_icon_name(device_icon(client))
        given = (config["device_names"] or {}).get(self.mac, "")  # also when it isn't connected
        self.title.set_label(given or client_title({**client, "name": ""}))
        address = client_address(client)
        self.address.set_label(f"{address} · {client['hostname']}" if given and client["hostname"] else address)
        passes = guest_passes(data)
        ends = passes.get(self.mac) if passes else None
        gone: List[Badge] = [] if connected else [Badge("Not connected", "warning")]
        self.badges.show(gone + client_badges(client, own_cap, ends))
        self.tiles.show(device_tiles(client))
        since = StatTile("Since the start", units.data_size(client["used_bytes"]) or "–")
        # A device the history doesn't have yet, or won't without a watcher: "–", not 0.
        history = self.window.usage
        counted = history if history and any(self.mac in day for day in history.values()) else None
        self.used_tiles.show([since, *period_tiles(counted, date.today(), self.mac)])

        usage = cap_usage(client, config["data_cap_period"] if caps is not None else None)
        self.cap_use.show(usage, client["capped"])

        if start:
            self.length.set_selected(PASS_LENGTHS.index("3h"))
        self.name_setting.show(given, start)
        self.limit_row.set_visible(limit is not None)
        self._limit_before, self._cap_before = limit or None, own_cap
        if limit is not None:
            self.limit_setting.show(str(max(round(limit / 100), 1) * 100) if limit else NO_LIMIT, start)
        self.cap_row.set_visible(caps is not None)
        self._offer_caps(own_cap, config["data_cap"])
        self.cap_setting.show(device_cap_value(own_cap), start)

        self._show_internet(client, data, connected, start)
        self.disconnect.set_sensitive(connected)
        can_block = data["hotspot"] is not None and data["hotspot"]["method"] == "hostapd"
        self.block.set_sensitive(can_block)
        self.guest_row.set_visible(passes is not None)
        self._show_pass(ends, can_block)
        self.block_row.set_subtitle("It can't join until you unblock it" if can_block else "Needs hostapd mode")

    def _show_internet(self, client: ClientJson, data: Status, connected: bool, start: bool) -> None:
        state = internet(data, client, connected)
        self._paused = state.paused
        self.pause.set_label("Resume" if state.paused else "Pause")
        self.pause_row.set_subtitle(state.text)
        times = downtimes(data)
        self.downtime.set_visible(times is not None)
        when = times.get(self.mac) if times else None
        self._downtime_before = when
        self.downtime.set_subtitle(downtime_text(when))
        self.remove_downtime.set_visible(when is not None)
        self.downtime_setting.show(when or "", start)

    # ── its settings ──────────────────────────────────────────────────────────

    def _offer_caps(self, own: Optional[int], profile: Optional[int]) -> None:
        """The caps to choose from, keeping the one chosen."""
        choices = device_cap_options(own, profile)
        if choices.labels == self.cap_choices.labels:
            return
        chosen = self._chosen_cap()
        self.cap_choices = choices
        self._cap_model.splice(0, self._cap_model.get_n_items(), choices.labels)
        self._choose_cap(chosen)

    def _chosen_cap(self) -> str:
        return self.cap_choices.at(self.cap.get_selected()).value

    def _choose_cap(self, value: str) -> None:
        self.cap.set_selected(self.cap_choices.index(value))

    def _rename(self) -> None:
        name = self.name_setting.read()
        if self.name_setting.changed():
            self._act(lambda b, mac: b.rename(mac, name))

    def _limit(self) -> None:
        self.rate.update()  # what is typed counts without leaving the field
        kbps = self.limit_setting.read()
        if kbps != NO_LIMIT:
            self._act(lambda b, mac: b.limit(mac, int(kbps)))
            return
        before = self._limit_before
        self._act(
            lambda b, mac: b.unlimit(mac), undo=(lambda b, mac: b.limit(mac, before)) if before is not None else None
        )

    def _set_cap(self) -> None:
        value = self._chosen_cap()
        before = device_cap_value(self._cap_before)
        removes = value in ("", "off") and self._cap_before
        self._act(lambda b, mac: b.cap(mac, value), undo=(lambda b, mac: b.cap(mac, before)) if removes else None)

    def _pause(self) -> None:
        paused = self._paused
        self._act(lambda b, mac: b.resume(mac) if paused else b.pause(mac))

    def _typed_downtime(self) -> str:
        days = self._down_days.at(self.down_days.get_selected()).value
        return f"{self.down_from.get_text().strip()}-{self.down_until.get_text().strip()} {days}"

    def _write_downtime(self, when: str) -> None:
        """Show ``when`` ("21:00-07:00 daily"; "": a suggestion) in the fields."""
        times, _, days = (when or "21:00-07:00 daily").partition(" ")
        start, _, end = times.partition("-")
        self.down_from.set_text(start)
        self.down_until.set_text(end)
        if self._down_days.get(days) is None:  # set with the CLI: offer them
            self._down_days = downtime_day_options(days)
            self._down_days_model.splice(0, self._down_days_model.get_n_items(), self._down_days.labels)
        self.down_days.set_selected(self._down_days.index(days))

    def _set_downtime(self) -> None:
        try:
            times = downtime_times(self.down_from.get_text(), self.down_until.get_text())
        except ValueError as exc:
            self.window.toast(str(exc))
            return
        days = self._down_days.at(self.down_days.get_selected()).value
        self._act(lambda b, mac: b.downtime(mac, times, days))

    def _remove_downtime(self) -> None:
        times, _, days = (self._downtime_before or "").partition(" ")
        self._act(lambda b, mac: b.downtime(mac, "off", ""), undo=lambda b, mac: b.downtime(mac, times, days))

    def _show_pass(self, ends: Optional[str], can_block: bool) -> None:
        """Offer a guest pass, or to call off the one that ``ends`` then."""
        self._has_pass = ends is not None
        self.length.set_visible(not ends)
        self.guest.set_label("Call Off" if ends else "Give Pass")
        for w in (self.length, self.guest):
            w.set_sensitive(can_block or bool(ends))
        if ends and not can_block:
            self.guest_row.set_subtitle(f"Until {units.moment(ends)}, but only hostapd mode can end it")
        elif ends:
            self.guest_row.set_subtitle(f"Blocked after {units.moment(ends)}")
        else:
            self.guest_row.set_subtitle("Blocked once the time is over" if can_block else "Needs hostapd mode")

    def _set_pass(self) -> None:
        length = "off" if self._has_pass else PASS_LENGTHS.at(self.length.get_selected()).value
        self._act(lambda b, mac: b.guest(mac, length))

    def _block(self) -> None:
        mac = self.mac

        def done() -> None:
            # It's among the list's Blocked devices now. Another device's page may be open by then.
            if self.mac == mac:
                self.close()

        self._act(lambda b, mac: b.disconnect(mac, block=True), done, undo=lambda b, mac: b.unblock(mac))

    def _act(self, call: Action, done: Optional[Callable[[], object]] = None, undo: Optional[Action] = None) -> None:
        """Run ``call``, and ``undo`` if asked to, for the device shown now, whichever is shown by then."""
        backend, mac = self.window.backend, self.mac
        self.window.run_privileged(
            lambda: call(backend, mac), done, undo=(lambda: undo(backend, mac)) if undo is not None else None
        )
