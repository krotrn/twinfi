"""Devices tab: the connected devices, each opening its own page, and what is saved for others."""

from __future__ import annotations

from typing import Callable, Collection, Dict, List, Mapping, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli import units
from twinfi_cli.schema import ClientJson, Detect, Status

from ..backend import Result
from ..compat import describe, esc
from ..helpers import (
    Badge,
    Speed,
    busiest_device,
    client_address,
    client_badges,
    client_title,
    client_usage,
    data_cap_value,
    device_caps,
    device_icon,
    device_speed,
    format_rate,
    guest_passes,
    saved_device,
    signal_icon,
)
from ..protocols import Window
from .device import DevicePage
from .widgets import Badges

Undo = Callable[[], Result]


class ClientRow:
    """A device at a glance; choosing it opens its page. Kept across refreshes, so focus isn't lost."""

    def __init__(self) -> None:
        self.widget = Adw.PreferencesRow(activatable=True)
        self.icon = Gtk.Image(valign=Gtk.Align.CENTER)
        self.icon.add_css_class("device-icon")
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("heading")
        self.usage = Gtk.Label(xalign=0, wrap=True)
        for style in ("caption", "dim-label", "numeric"):
            self.usage.add_css_class(style)
        self.badges = Badges()
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        self.speed = Gtk.Label(xalign=0, wrap=True)
        for style in ("caption", "numeric"):
            self.speed.add_css_class(style)
        for part in (self.title, self.usage, self.speed, self.badges.widget):
            text.append(part)
        self.signal = Gtk.Image(valign=Gtk.Align.CENTER)
        row = Gtk.Box(spacing=12)
        row.add_css_class("device-row")
        arrow = Gtk.Image(icon_name="go-next-symbolic", valign=Gtk.Align.CENTER)
        arrow.add_css_class("dim-label")
        for w in (self.icon, text, self.signal, arrow):
            row.append(w)
        self.widget.set_child(row)

    def update(
        self,
        client: ClientJson,
        own_cap: Optional[int],
        pass_ends: Optional[str],
        speed: Optional[Speed],
        busiest: bool,
    ) -> None:
        """``own_cap``: its own data cap in MB, if it has one (0: no cap for it); ``pass_ends``: when its
        guest pass does, if it has one; ``speed``: now, if known; ``busiest``: it uses most of it."""
        self.icon.set_from_icon_name(device_icon(client))
        self.title.set_label(client_title(client))
        # Without a name, its address tells it from the others.
        nameless = "" if client["name"] or client["hostname"] else client_address(client)
        self.usage.set_label("\n".join(line for line in (nameless, client_usage(client)) if line))
        self.usage.set_visible(bool(self.usage.get_label()))
        signal = signal_icon(client["signal_dbm"])
        self.signal.set_from_icon_name(signal or None)
        self.signal.set_visible(bool(signal))
        self.signal.set_tooltip_text(f"{units.signal_quality(client['signal_dbm']).capitalize()} signal")
        self.speed.set_label(device_speed(speed))
        self.speed.set_visible(speed is not None)
        badges = [Badge("Using the most now", "warning")] if busiest else []
        self.badges.show(badges + client_badges(client, own_cap, pass_ends))
        said = [self.title.get_label(), self.usage.get_label(), self.speed.get_label()]
        signal_text = self.signal.get_tooltip_text() if signal else ""
        describe(self.widget, ". ".join(t for t in (*said, signal_text, *(b.text for b in self.badges.shown)) if t))


class ClientsPage:
    def __init__(self, window: Window):
        self.window = window
        self.rows: Dict[str, ClientRow] = {}
        self.blocked_rows: Dict[str, Adw.ActionRow] = {}
        self.unblock_buttons: Dict[str, Gtk.Button] = {}
        self.limit_rows: Dict[str, Adw.ActionRow] = {}
        self.unlimit_buttons: Dict[str, Gtk.Button] = {}
        self.cap_rows: Dict[str, Adw.ActionRow] = {}
        self.uncap_buttons: Dict[str, Gtk.Button] = {}
        self.pass_rows: Dict[str, Adw.ActionRow] = {}
        self.unpass_buttons: Dict[str, Gtk.Button] = {}
        self._saved_limits: Mapping[str, int] = {}  # as shown, for Undo
        self._saved_caps: Mapping[str, int] = {}
        self._listening = False
        self._names: Mapping[str, str] = {}  # MAC -> the name you gave the device

        self.widget = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.empty = Adw.StatusPage(icon_name="network-wireless-offline-symbolic")
        self.widget.add_named(self.empty, "empty")

        self.page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(title="Connected devices")
        self.blocked = Adw.PreferencesGroup(
            title="Blocked devices", description="These devices can't join until unblocked."
        )
        self.limits = Adw.PreferencesGroup(
            title="Speed limits", description="Saved for devices that aren't connected; they apply when they join."
        )
        self.caps = Adw.PreferencesGroup(
            title="Data caps", description="Devices with a cap of their own that aren't connected."
        )
        self.passes = Adw.PreferencesGroup(
            title="Guest passes", description="Devices that aren't connected; they may join until the time given."
        )
        self.page.add(self.group)
        self.page.add(self.blocked)
        self.page.add(self.limits)
        self.page.add(self.caps)
        self.page.add(self.passes)
        self.widget.add_named(self.page, "list")
        self.device = DevicePage(window, self.show_list)
        self.widget.add_named(self.device.widget, "device")
        self._list = "empty"  # what the tab shows while no device is open: "empty" or "list"

    # ── one device's page ─────────────────────────────────────────────────────

    def open_device(self, mac: str) -> None:
        data = self.window.data
        client = next((client for client in data["clients"] if client["mac"] == mac), None) if data else None
        if data and client:
            self.widget.set_visible_child_name("device")
            self.device.open(client, data)

    def show_list(self) -> None:
        """Leave the device's page, back to its row."""
        self.widget.set_visible_child_name(self._list)
        row = self.rows.get(self.device.mac)
        if row is not None:
            row.widget.grab_focus()

    def _show(self, name: str) -> None:
        self._list = name
        if self.widget.get_visible_child_name() != "device":
            self.widget.set_visible_child_name(name)

    def _on_row_activated(self, _list: Gtk.ListBox, chosen: Gtk.ListBoxRow) -> None:
        for mac, row in self.rows.items():
            if row.widget is chosen:
                self.open_device(mac)
                return

    # ── the list ──────────────────────────────────────────────────────────────

    def update(self, data: Optional[Status], detect: Optional[Detect]) -> None:
        self._update_list(data)
        if self.widget.get_visible_child_name() == "device":
            self.device.update(data)

    def _update_list(self, data: Optional[Status]) -> None:
        hotspot = data.get("hotspot") if data else None
        clients = (data.get("clients") if data else None) or []
        config = data.get("config") if data else None
        # Blocks are saved in the profile: while the hotspot is off, show those, so they can be lifted.
        source = hotspot.get("blocked") if hotspot else config.get("blocked_macs") if config else None
        blocked = source or []
        # Saved speed limits; those of connected devices show in their rows.
        connected = {c["mac"] for c in clients}
        saved = (config.get("client_limits") if config else None) or {}
        limits = {mac: kbps for mac, kbps in saved.items() if mac not in connected}
        own_caps = device_caps(data) if data else None
        caps = {mac: mb for mac, mb in (own_caps or {}).items() if mac not in connected}
        all_passes = (guest_passes(data) if data else None) or {}
        passes = {mac: ends for mac, ends in all_passes.items() if mac not in connected and mac not in blocked}
        saved_any = bool(blocked or limits or caps or passes)
        if not hotspot and not saved_any:
            self.empty.set_title("Hotspot is off")
            self.empty.set_description("Devices that join your hotspot appear here.")
            self._show("empty")
            return
        self._names = (config.get("device_names") if config else None) or {}
        if not hotspot:
            self.empty.set_icon_name("network-wireless-offline-symbolic")
            self._show("list")
            self._sync_rows([], {}, {})
            self._sync_blocked(blocked)
            self._sync_limits(limits)
            self._sync_caps(caps)
            self._sync_passes(passes)
            return
        if not clients and not saved_any:
            self.empty.set_icon_name("network-wireless-hotspot-symbolic")
            self.empty.set_title("No devices yet")
            self.empty.set_description(
                f"Join “{esc(hotspot['ssid'])}” from another device, or use Share on the Hotspot tab."
            )
            self._show("empty")
            return
        self.empty.set_icon_name("network-wireless-offline-symbolic")
        self._show("list")

        self._sync_rows(clients, own_caps or {}, all_passes)
        self._sync_blocked(blocked)
        self._sync_limits(limits)
        self._sync_caps(caps)
        self._sync_passes(passes)

    def _sync_rows(self, clients: List[ClientJson], caps: Mapping[str, int], passes: Mapping[str, str]) -> None:
        seen, speeds = set(), self.window.speeds.devices
        busiest = busiest_device(speeds)
        for client in clients:
            mac = client["mac"]
            seen.add(mac)
            if mac not in self.rows:
                self.rows[mac] = ClientRow()
                self.group.add(self.rows[mac].widget)
                self._listen()
            self.rows[mac].update(client, caps.get(mac), passes.get(mac), speeds.get(mac), mac == busiest)
        for mac in list(self.rows):
            if mac not in seen:
                self.group.remove(self.rows.pop(mac).widget)
        self.group.set_visible(bool(self.rows))
        self.group.set_title(f"Connected devices ({len(self.rows)})")

    def _listen(self) -> None:
        """Open a device's page when its row is chosen: the group's list, there since its first row, says so."""
        rows = next(iter(self.rows.values())).widget.get_parent()
        if not self._listening and isinstance(rows, Gtk.ListBox):
            self._listening = True
            rows.connect("row-activated", self._on_row_activated)

    def _sync_blocked(self, blocked: Collection[str]) -> None:
        for mac in list(self.blocked_rows):
            if mac not in blocked:
                self.blocked.remove(self.blocked_rows.pop(mac))
                self.unblock_buttons.pop(mac, None)
        for mac in blocked:
            if mac not in self.blocked_rows:
                row = Adw.ActionRow()
                button = Gtk.Button(label="Unblock", valign=Gtk.Align.CENTER)
                button.connect(
                    "clicked", lambda _b, m=mac: self.window.run_privileged(lambda: self.window.backend.unblock(m))
                )
                row.add_suffix(button)
                self.blocked_rows[mac] = row
                self.unblock_buttons[mac] = button
                self.blocked.add(row)
            self._label(self.blocked_rows[mac], mac)
            describe(self.unblock_buttons[mac], f"Unblock {saved_device(mac, self._names)[0]}")
        self.blocked.set_visible(bool(self.blocked_rows))

    def _label(self, row: Adw.ActionRow, mac: str) -> None:
        title, subtitle = saved_device(mac, self._names)
        row.set_title(esc(title))
        row.set_subtitle(esc(subtitle))

    def _sync_limits(self, limits: Mapping[str, int]) -> None:
        self._saved_limits = limits
        texts = {mac: f"Limited to {format_rate(kbps)}" for mac, kbps in limits.items()}
        backend = self.window.backend

        def restore(mac: str) -> Undo:
            kbps = self._saved_limits[mac]
            return lambda: backend.limit(mac, kbps)

        self._sync_saved(
            self.limits, self.limit_rows, self.unlimit_buttons, texts, "Remove limit", backend.unlimit, restore
        )

    def _sync_caps(self, caps: Mapping[str, int]) -> None:
        self._saved_caps = caps
        texts = {mac: units.megabytes(mb) if mb else "No data cap" for mac, mb in caps.items()}
        backend = self.window.backend

        def restore(mac: str) -> Undo:
            value = data_cap_value(self._saved_caps[mac])
            return lambda: backend.cap(mac, value)

        self._sync_saved(
            self.caps, self.cap_rows, self.uncap_buttons, texts, "Remove cap", lambda mac: backend.cap(mac, ""), restore
        )

    def _sync_passes(self, passes: Mapping[str, str]) -> None:
        texts = {mac: f"Until {units.moment(ends)}" for mac, ends in passes.items()}
        backend = self.window.backend
        self._sync_saved(
            self.passes, self.pass_rows, self.unpass_buttons, texts, "Call off", lambda mac: backend.guest(mac, "off")
        )

    def _sync_saved(
        self,
        group: Adw.PreferencesGroup,
        rows: Dict[str, Adw.ActionRow],
        buttons: Dict[str, Gtk.Button],
        texts: Mapping[str, str],
        label: str,
        remove: Callable[[str], Result],
        restore: Optional[Callable[[str], Undo]] = None,
    ) -> None:
        """A row in ``group`` per device of ``texts`` (MAC -> what is saved for it), with a button to ``remove``
        it. ``restore`` gives what puts back what is saved for a device then."""

        def removal(mac: str) -> None:
            self.window.run_privileged(lambda: remove(mac), undo=restore(mac) if restore else None)

        for mac in list(rows):
            if mac not in texts:
                group.remove(rows.pop(mac))
                buttons.pop(mac, None)
        for mac, text in texts.items():
            if mac not in rows:
                row = Adw.ActionRow()
                button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _b, m=mac: removal(m))
                row.add_suffix(button)
                rows[mac] = row
                buttons[mac] = button
                group.add(row)
            title, named_mac = saved_device(mac, self._names)
            rows[mac].set_title(esc(title))
            describe(buttons[mac], f"{label} for {title}")
            rows[mac].set_subtitle(esc(f"{named_mac} · {text}" if named_mac else text))
        group.set_visible(bool(rows))
