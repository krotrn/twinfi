"""One device: its connection in numbers, its data cap, name and limits, disconnecting and blocking."""

from __future__ import annotations

from datetime import date
from typing import Callable, Dict, List, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli import units
from twinfi_cli.schema import ClientJson, Status

from ..backend import TwinfiBackend
from ..compat import EntryField, describe
from ..helpers import (
    NO_GROUP,
    PASS_LENGTHS,
    Badge,
    Ports,
    StatTile,
    blocked_sites,
    cap_usage,
    client_address,
    client_badges,
    client_title,
    device_cap_options,
    device_cap_value,
    device_caps,
    device_downtime_text,
    device_group,
    device_icon,
    device_limit,
    device_ports,
    device_tiles,
    downtimes,
    group_options,
    guest_passes,
    internet,
    period_tiles,
    screen_text,
    screen_times,
    sites_problem,
    typed_limit,
    typed_port,
)
from ..protocols import Window
from .internet import Action, Calls, InternetSettings, Shown
from .sites import SiteCalls, SiteList, device_sites
from .widgets import Badges, CapCard, ChoiceSetting, Setting, Tiles, back_button, back_on_keys

NO_LIMIT = "0"
CALLS = Calls(TwinfiBackend.pause, TwinfiBackend.resume, TwinfiBackend.screen_time, TwinfiBackend.downtime)


class DevicePage:
    """Shown in the Devices tab in place of the list, from :meth:`open` until ``closed`` is called."""

    def __init__(self, window: Window, closed: Callable[[], object]):
        self.window = window
        self.close = closed
        self.mac = ""
        self._has_pass = False
        self._fixed = False
        self._limit_before: Optional[int] = None  # its own limit (kbit/s) and cap (MB) as saved, for Undo
        self._cap_before: Optional[int] = None
        self._client: Optional[ClientJson] = None  # as last seen: it may leave while the page is open
        self.widget = Adw.PreferencesPage()
        self._build_header()
        self._build_numbers()
        self._build_settings()
        self.internet = InternetSettings(self.window, self._act, CALLS)
        self.widget.add(self.internet.group)
        self.sites = SiteList(self.window, "Blocked sites", "For this device alone.", self._site_calls)
        self.widget.add(self.sites.group)
        self._build_ports()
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

        self.cap = ChoiceSetting(device_cap_options(None, None), self._set_cap)
        self.cap_row = Adw.ActionRow(title="Data cap", subtitle="Slowed once it used this much")
        self.group = ChoiceSetting(NO_GROUP, self._set_group)
        self.group_row = Adw.ActionRow(title="Group", subtitle="Shares the limits set under Settings, Groups")
        for row, field, button in (
            (self.limit_row, self.rate, self.apply_limit),
            (self.cap_row, self.cap.field, self.cap.button),
            (self.group_row, self.group.field, self.group.button),
        ):
            row.add_suffix(field)
            row.add_suffix(button)
        for each in (self.name.widget, self.limit_row, self.cap_row, self.group_row):
            group.add(each)
        self.widget.add(group)

    @staticmethod
    def _apply(clicked: Callable[[], object]) -> Gtk.Button:
        button = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER, sensitive=False)
        button.connect("clicked", lambda *_: clicked())
        return button

    def _build_ports(self) -> None:
        """A fixed address, and ports of this computer that lead to the device."""
        self.fix_address = Gtk.Button(valign=Gtk.Align.CENTER)
        self.fix_address.connect("clicked", lambda *_: self._fix_address())
        self.address_row = Adw.ActionRow(title="Fixed address")
        self.address_row.add_suffix(self.fix_address)

        self.port, self.to_port = (
            EntryField("Port on this computer"),
            EntryField("Port on the device, if another"),
        )
        self.protocol = Adw.ComboRow(title="Protocol")
        self.protocol.set_model(Gtk.StringList.new(["TCP", "UDP"]))
        self.add_port = Gtk.Button(label="Forward", valign=Gtk.Align.CENTER, sensitive=False)
        self.add_port.connect("clicked", lambda *_: self._forward())
        self.port.on_change(lambda: self.add_port.set_sensitive(bool(self.port.get_text().strip())))
        add = Adw.ActionRow(title="Others reach the device at this computer's address")
        add.add_suffix(self.add_port)
        self.port_form = Adw.ExpanderRow(title="Forward a port", subtitle="For a game or a server on the device")
        for row in (self.port.widget, self.to_port.widget, self.protocol, add):
            self.port_form.add_row(row)
        self.port_rows: Dict[str, Adw.ActionRow] = {}  # "8080/tcp" -> its row
        self.port_buttons: Dict[str, Gtk.Button] = {}
        self.ports_group = Adw.PreferencesGroup(title="Address and ports")
        self.ports_group.add(self.address_row)
        self.ports_group.add(self.port_form)
        self.widget.add(self.ports_group)

    def _build_actions(self) -> None:
        self.disconnect = Gtk.Button(label="Disconnect", valign=Gtk.Align.CENTER)
        self.disconnect.connect("clicked", lambda *_: self._act(self.disconnect, lambda b, mac: b.disconnect(mac)))
        disconnect_row = Adw.ActionRow(title="Disconnect", subtitle="It can join again")
        disconnect_row.add_suffix(self.disconnect)
        self.block = Gtk.Button(label="Block", valign=Gtk.Align.CENTER)
        self.block.add_css_class("destructive-action")
        self.block.connect("clicked", lambda *_: self._block())
        block_row = Adw.ActionRow(title="Block", subtitle="It can't join until you unblock it")
        block_row.add_suffix(self.block)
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
        group.add(block_row)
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
        limit = device_limit(data, client, connected)
        if not connected:  # what it used and its limits were as of then; the limit may have changed since
            client = {**client, "limit_kbps": limit, "capped": False, "cap_bytes": None, "paused": False}
        self.icon.set_from_icon_name(device_icon(client))
        given = (config["device_names"] or {}).get(self.mac, "")  # also when it isn't connected
        self.title.set_label(given or client_title({**client, "name": ""}))
        address = client_address(client)
        if client.get("person"):
            address += f" · joined with {client['person']}'s password"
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
        self.cap.show(device_cap_options(own_cap, config["data_cap"]), device_cap_value(own_cap), start)

        self._show_internet(client, data, connected, start)
        self.sites.group.set_visible(sites_problem(data) is None)
        self.sites.show(blocked_sites(data, self.mac), start)
        self._show_ports(device_ports(data, self.mac), start)
        self.disconnect.set_sensitive(connected)
        running = data["hotspot"] is not None
        self.block.set_sensitive(running)
        self.guest_row.set_visible(passes is not None)
        self._show_pass(ends, running)

    def _show_internet(self, client: ClientJson, data: Status, connected: bool, start: bool) -> None:
        state, limits, times = internet(data, client, connected), screen_times(data), downtimes(data)
        minutes, when = (limits or {}).get(self.mac), (times or {}).get(self.mac)
        group = device_group(data, self.mac)
        shown = Shown(
            state.paused,
            state.text,
            minutes,
            screen_text(minutes, client["screen_time_seconds"], group),
            when,
            device_downtime_text(when, group),
        )
        self.internet.show(shown, start, known=limits is not None)
        names = group_options(data)
        self.group_row.set_visible(names is not None)
        if names is not None:
            self.group.show(names, group[0] if group else "", start)

    def _show_ports(self, ports: Optional[Ports], start: bool) -> None:
        self.ports_group.set_visible(ports is not None)
        if start:
            self.port_form.set_expanded(False)
            for field in (self.port, self.to_port):
                field.set_text("")
        fixed, about, forwards = ports or Ports(False, "", {})
        self._fixed = fixed
        self.address_row.set_subtitle(about)
        self.fix_address.set_label("Remove" if fixed else "Keep This One")
        for outside in [each for each in self.port_rows if each not in forwards]:
            self.ports_group.remove(self.port_rows.pop(outside))
            self.port_buttons.pop(outside)
        for outside, text in forwards.items():
            if outside not in self.port_rows:
                button = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _button, each=outside: self._unforward(each))
                row = Adw.ActionRow()
                row.add_suffix(button)
                self.port_rows[outside], self.port_buttons[outside] = row, button
                self.ports_group.add(row)
            self.port_rows[outside].set_title(text)
            describe(self.port_buttons[outside], f"Stop forwarding {text}")

    # ── its settings ──────────────────────────────────────────────────────────

    def _rename(self) -> None:
        name = self.name_setting.read()
        if self.name_setting.changed():
            self._act(self.save_name, lambda b, mac: b.rename(mac, name))

    def _limit(self) -> None:
        self.rate.update()  # what is typed counts without leaving the field
        kbps = self.limit_setting.read()
        if kbps != NO_LIMIT:
            self._act(self.apply_limit, lambda b, mac: b.limit(mac, int(kbps)))
            return
        before = self._limit_before
        self._act(
            self.apply_limit,
            lambda b, mac: b.unlimit(mac),
            undo=(lambda b, mac: b.limit(mac, before)) if before is not None else None,
        )

    def _set_cap(self) -> None:
        value = self.cap.chosen()
        before = device_cap_value(self._cap_before)
        removes = value in ("", "off") and self._cap_before
        self._act(
            self.cap.button,
            lambda b, mac: b.cap(mac, value),
            undo=(lambda b, mac: b.cap(mac, before)) if removes else None,
        )

    def _fix_address(self) -> None:
        fixed = self._fixed
        self._act(self.fix_address, lambda b, mac: b.fix_address(mac, not fixed))

    def _forward(self) -> None:
        try:
            port = typed_port(self.port.get_text())
            to_port = typed_port(self.to_port.get_text() or port)
        except ValueError as exc:
            self.window.toast(str(exc))
            return
        udp = self.protocol.get_selected() == 1
        self._act(
            self.add_port,
            lambda b, mac: b.forward(mac, port, to_port, udp),
            done=lambda: self.port_form.set_expanded(False),
        )

    def _unforward(self, outside: str) -> None:
        self._act(self.port_buttons[outside], lambda b, _mac: b.unforward(outside))

    def _set_group(self) -> None:
        name, before = self.group.chosen(), self.group.setting.saved
        if name:
            self._act(self.group.button, lambda b, mac: b.add_to_group(name, mac))
        else:
            self._act(
                self.group.button,
                lambda b, mac: b.remove_from_group(before, mac),
                undo=lambda b, mac: b.add_to_group(before, mac),
            )

    def _show_pass(self, ends: Optional[str], running: bool) -> None:
        """Offer a guest pass, or to call off the one that ``ends`` then."""
        self._has_pass = ends is not None
        self.length.set_visible(not ends)
        self.guest.set_label("Call Off" if ends else "Give Pass")
        for w in (self.length, self.guest):
            w.set_sensitive(running or bool(ends))
        self.guest_row.set_subtitle(f"Blocked after {units.moment(ends)}" if ends else "Blocked once the time is over")

    def _set_pass(self) -> None:
        length = "off" if self._has_pass else PASS_LENGTHS.at(self.length.get_selected()).value
        self._act(self.guest, lambda b, mac: b.guest(mac, length))

    def _block(self) -> None:
        mac = self.mac

        def done() -> None:
            # It's among the list's Blocked devices now. Another device's page may be open by then.
            if self.mac == mac:
                self.close()

        self._act(self.block, lambda b, mac: b.disconnect(mac, block=True), done, undo=lambda b, mac: b.unblock(mac))

    def _site_calls(self) -> SiteCalls:
        return device_sites(self.window.backend, self.mac)

    def _act(
        self, at: Gtk.Widget, call: Action, done: Optional[Callable[[], object]] = None, undo: Optional[Action] = None
    ) -> None:
        """Run ``call`` for the button ``at`` and the device shown now; ``undo`` is for that one too."""
        backend, mac = self.window.backend, self.mac
        self.window.run_privileged(
            at, lambda: call(backend, mac), done, undo=(lambda: undo(backend, mac)) if undo is not None else None
        )
