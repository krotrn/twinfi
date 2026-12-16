"""Clients tab: one row per connected device with speed-limit / disconnect / block actions."""

from __future__ import annotations

from typing import Callable, Collection, Dict, List, Mapping, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.config import validate
from twinfi_cli.schema import ClientJson, Detect, Status

from ..backend import Result, TwinfiBackend
from ..compat import esc
from ..helpers import client_subtitle, client_title, format_rate, saved_device
from ..protocols import Window


class ClientRow:
    """A device row. Kept across refreshes so an open menu isn't destroyed."""

    def __init__(self, page: ClientsPage, mac: str):
        self.page = page
        self.mac = mac
        self.widget = Adw.ActionRow()
        self.widget.add_prefix(Gtk.Image(icon_name="computer-symbolic"))

        menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Actions")
        menu.add_css_class("flat")
        self.popover = Gtk.Popover()
        menu.set_popover(self.popover)
        self.widget.add_suffix(menu)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6
        )
        name_label = Gtk.Label(label="Name", xalign=0)
        name_label.add_css_class("heading")
        self.name = Gtk.Entry(max_length=validate.DEVICE_NAME_MAX)
        self.name.connect("activate", lambda *_: self._rename())
        self.save_name = Gtk.Button(label="Save Name")
        self.save_name.connect("clicked", lambda *_: self._rename())
        self.popover.connect("show", lambda *_: self.name.set_text(self._given_name))
        self._given_name = ""
        label = Gtk.Label(label="Speed limit (Mbit/s)", xalign=0)
        label.add_css_class("heading")
        self.rate = Gtk.SpinButton.new_with_range(0.1, 1000, 0.5)
        self.rate.set_digits(1)
        self.rate.set_value(8)
        limit_buttons = Gtk.Box(spacing=6, homogeneous=True)
        self.apply_btn = Gtk.Button(label="Apply")
        self.apply_btn.add_css_class("suggested-action")
        self.apply_btn.connect("clicked", lambda *_: self._act(self._limit))
        self.remove_btn = Gtk.Button(label="Remove")
        self.remove_btn.connect("clicked", lambda *_: self._act(lambda b: b.unlimit(self.mac)))
        limit_buttons.append(self.apply_btn)
        limit_buttons.append(self.remove_btn)
        disconnect = Gtk.Button(label="Disconnect")
        disconnect.add_css_class("flat")
        disconnect.connect("clicked", lambda *_: self._act(lambda b: b.disconnect(self.mac)))
        self.block = Gtk.Button(label="Disconnect and block")
        self.block.add_css_class("flat")
        self.block.add_css_class("error")
        self.block.connect("clicked", lambda *_: self._act(lambda b: b.disconnect(self.mac, block=True)))
        widgets: List[Gtk.Widget] = [name_label, self.name, self.save_name, Gtk.Separator()]
        widgets += [label, self.rate, limit_buttons, Gtk.Separator(), disconnect, self.block]
        for w in widgets:
            box.append(w)
        self.popover.set_child(box)

    def update(self, client: ClientJson, can_block: bool) -> None:
        self._given_name = client.get("name") or ""
        self.name.set_placeholder_text(client.get("hostname") or "Unknown device")
        self.widget.set_title(esc(client_title(client)))
        self.widget.set_subtitle(esc(client_subtitle(client)))
        self.remove_btn.set_sensitive(bool(client.get("limit_kbps")))
        self.block.set_visible(can_block)

    def _rename(self) -> None:
        name = self.name.get_text().strip()
        if name == self._given_name:
            self.popover.popdown()
            return
        self._act(lambda b: b.rename(self.mac, name))

    def _limit(self, backend: TwinfiBackend) -> Result:
        return backend.limit(self.mac, int(self.rate.get_value() * 1000))

    def _act(self, call: Callable[[TwinfiBackend], Result]) -> None:
        self.popover.popdown()
        backend = self.page.window.backend
        self.page.window.run_privileged(lambda: call(backend))


class ClientsPage:
    def __init__(self, window: Window):
        self.window = window
        self.rows: Dict[str, ClientRow] = {}
        self.blocked_rows: Dict[str, Adw.ActionRow] = {}
        self.unblock_buttons: Dict[str, Gtk.Button] = {}
        self.limit_rows: Dict[str, Adw.ActionRow] = {}
        self.unlimit_buttons: Dict[str, Gtk.Button] = {}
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
        self.page.add(self.group)
        self.page.add(self.blocked)
        self.page.add(self.limits)
        self.widget.add_named(self.page, "list")

    def update(self, data: Optional[Status], detect: Optional[Detect]) -> None:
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
        if not hotspot and not blocked and not limits:
            self.empty.set_title("Hotspot is off")
            self.empty.set_description("Devices that join your hotspot appear here.")
            self.widget.set_visible_child_name("empty")
            return
        self._names = (config.get("device_names") if config else None) or {}
        if not hotspot:
            self.empty.set_icon_name("network-wireless-offline-symbolic")
            self.widget.set_visible_child_name("list")
            self._sync_rows([], False)
            self._sync_blocked(blocked)
            self._sync_limits(limits)
            return
        if not clients and not blocked and not limits:
            self.empty.set_icon_name("network-wireless-hotspot-symbolic")
            self.empty.set_title("No devices yet")
            self.empty.set_description(
                f"Join “{esc(hotspot['ssid'])}” from another device, or use Share on the Hotspot tab."
            )
            self.widget.set_visible_child_name("empty")
            return
        self.empty.set_icon_name("network-wireless-offline-symbolic")
        self.widget.set_visible_child_name("list")

        can_block = hotspot.get("method") == "hostapd"
        self.group.set_description(None if can_block else "Blocking devices needs hostapd mode.")
        self._sync_rows(clients, can_block)
        self._sync_blocked(blocked)
        self._sync_limits(limits)

    def _sync_rows(self, clients: List[ClientJson], can_block: bool) -> None:
        seen = set()
        for client in clients:
            mac = client["mac"]
            seen.add(mac)
            if mac not in self.rows:
                self.rows[mac] = ClientRow(self, mac)
                self.group.add(self.rows[mac].widget)
            self.rows[mac].update(client, can_block)
        for mac in list(self.rows):
            if mac not in seen:
                self.group.remove(self.rows.pop(mac).widget)
        self.group.set_visible(bool(self.rows))
        self.group.set_title(f"Connected devices ({len(self.rows)})")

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
        self.blocked.set_visible(bool(self.blocked_rows))

    def _label(self, row: Adw.ActionRow, mac: str) -> None:
        title, subtitle = saved_device(mac, self._names)
        row.set_title(esc(title))
        row.set_subtitle(esc(subtitle))

    def _sync_limits(self, limits: Dict[str, int]) -> None:
        for mac in list(self.limit_rows):
            if mac not in limits:
                self.limits.remove(self.limit_rows.pop(mac))
                self.unlimit_buttons.pop(mac, None)
        for mac, kbps in limits.items():
            if mac not in self.limit_rows:
                row = Adw.ActionRow()
                button = Gtk.Button(label="Remove limit", valign=Gtk.Align.CENTER)
                button.connect(
                    "clicked", lambda _b, m=mac: self.window.run_privileged(lambda: self.window.backend.unlimit(m))
                )
                row.add_suffix(button)
                self.limit_rows[mac] = row
                self.unlimit_buttons[mac] = button
                self.limits.add(row)
            title, named_mac = saved_device(mac, self._names)
            self.limit_rows[mac].set_title(esc(title))
            limit = f"Limited to {format_rate(kbps)}"
            self.limit_rows[mac].set_subtitle(esc(f"{named_mac} · {limit}" if named_mac else limit))
        self.limits.set_visible(bool(self.limit_rows))
