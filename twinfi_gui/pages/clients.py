"""Clients tab: one row per connected device with name / speed-limit / data-cap / disconnect / block actions."""

from __future__ import annotations

from typing import Callable, Collection, Dict, List, Mapping, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli import units
from twinfi_cli.config import validate
from twinfi_cli.schema import ClientJson, Detect, Status

from ..backend import Result, TwinfiBackend
from ..compat import esc
from ..helpers import (
    Badge,
    client_address,
    client_badges,
    client_title,
    client_usage,
    device_cap_options,
    device_cap_value,
    device_caps,
    device_icon,
    format_rate,
    saved_device,
    signal_icon,
)
from ..protocols import Window


class ClientRow:
    """A device row. Kept across refreshes so an open menu isn't destroyed."""

    def __init__(self, page: ClientsPage, mac: str):
        self.page = page
        self.mac = mac
        menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Actions")
        menu.add_css_class("flat")
        self.popover = Gtk.Popover()
        menu.set_popover(self.popover)
        self._build_row(menu)
        self._build_menu()

    def _build_row(self, menu: Gtk.MenuButton) -> None:
        """The device at a glance: what it is, what it used, its limits and its signal."""
        self.widget = Adw.PreferencesRow(activatable=False)
        self.icon = Gtk.Image(valign=Gtk.Align.CENTER)
        self.icon.add_css_class("device-icon")
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("heading")
        self.usage = Gtk.Label(xalign=0, wrap=True)
        for style in ("caption", "dim-label", "numeric"):
            self.usage.add_css_class(style)
        self.badges = Gtk.Box(spacing=6, margin_top=4)
        self._shown_badges: List[Badge] = []
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        for part in (self.title, self.usage, self.badges):
            text.append(part)
        self.signal = Gtk.Image(valign=Gtk.Align.CENTER)
        row = Gtk.Box(spacing=12)
        row.add_css_class("device-row")
        parts: List[Gtk.Widget] = [self.icon, text, self.signal, menu]
        for w in parts:
            row.append(w)
        self.widget.set_child(row)

    def _build_menu(self) -> None:
        """Its address, name and limits, disconnecting and blocking."""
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
        self._build_cap()
        disconnect = Gtk.Button(label="Disconnect")
        disconnect.add_css_class("flat")
        disconnect.connect("clicked", lambda *_: self._act(lambda b: b.disconnect(self.mac)))
        self.block = Gtk.Button(label="Disconnect and block")
        self.block.add_css_class("flat")
        self.block.add_css_class("error")
        self.block.connect("clicked", lambda *_: self._act(lambda b: b.disconnect(self.mac, block=True)))
        self.address = Gtk.Label(xalign=0)
        self.address.add_css_class("caption")
        self.address.add_css_class("dim-label")
        widgets: List[Gtk.Widget] = [self.address, name_label, self.name, self.save_name, Gtk.Separator()]
        widgets += [label, self.rate, limit_buttons, Gtk.Separator(), self.cap_box, disconnect, self.block]
        for w in widgets:
            box.append(w)
        self.popover.set_child(box)

    def _build_cap(self) -> None:
        """The device's own data cap."""
        self._own_cap: Optional[int] = None  # MB; 0: no cap for it; None: the profile's
        self._profile_cap: Optional[int] = None
        self.cap_choices = device_cap_options(None, None)
        self._cap_model = Gtk.StringList.new(self.cap_choices.labels)
        self.cap = Gtk.DropDown(model=self._cap_model)
        self.apply_cap = Gtk.Button(label="Set Data Cap")
        self.apply_cap.connect("clicked", lambda *_: self._set_cap())
        self.popover.connect("show", lambda *_: self._show_cap())
        label = Gtk.Label(label="Data cap", xalign=0)
        label.add_css_class("heading")
        self.cap_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        cap_widgets: List[Gtk.Widget] = [label, self.cap, self.apply_cap, Gtk.Separator()]
        for w in cap_widgets:
            self.cap_box.append(w)

    def _show_cap(self) -> None:
        self.cap_choices = device_cap_options(self._own_cap, self._profile_cap)
        self._cap_model.splice(0, self._cap_model.get_n_items(), self.cap_choices.labels)
        self.cap.set_selected(self.cap_choices.index(device_cap_value(self._own_cap)))

    def _set_cap(self) -> None:
        value = self.cap_choices.at(self.cap.get_selected()).value
        if value == device_cap_value(self._own_cap):
            self.popover.popdown()
            return
        self._act(lambda b: b.cap(self.mac, value))

    def update_cap(self, caps: Optional[Mapping[str, int]], profile_cap: Optional[int]) -> None:
        """The devices' own ``caps`` (None: unknown, so not offered) and the profile's."""
        self.cap_box.set_visible(caps is not None)
        self._own_cap = caps.get(self.mac) if caps else None
        self._profile_cap = profile_cap

    def update(self, client: ClientJson, can_block: bool) -> None:
        self._given_name = client.get("name") or ""
        self.name.set_placeholder_text(client.get("hostname") or "Unknown device")
        self.icon.set_from_icon_name(device_icon(client))
        self.title.set_label(client_title(client))
        # Without a name, its address tells it from the others.
        nameless = "" if client["name"] or client["hostname"] else client_address(client)
        self.usage.set_label("\n".join(line for line in (nameless, client_usage(client)) if line))
        self.usage.set_visible(bool(self.usage.get_label()))
        self.address.set_label(client_address(client))
        signal = signal_icon(client["signal_dbm"])
        self.signal.set_from_icon_name(signal or None)
        self.signal.set_visible(bool(signal))
        self.signal.set_tooltip_text(f"{units.signal_quality(client['signal_dbm']).capitalize()} signal")
        self._show_badges(client_badges(client, self._own_cap))
        self.remove_btn.set_sensitive(bool(client.get("limit_kbps")))
        self.block.set_visible(can_block)

    def _show_badges(self, badges: List[Badge]) -> None:
        self.badges.set_visible(bool(badges))
        if badges == self._shown_badges:
            return
        self._shown_badges = badges
        child = self.badges.get_first_child()
        while child is not None:
            self.badges.remove(child)
            child = self.badges.get_first_child()
        for badge in badges:
            label = Gtk.Label(label=badge.text, ellipsize=Pango.EllipsizeMode.END)
            for style in ("badge", badge.style):
                if style:
                    label.add_css_class(style)
            self.badges.append(label)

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
        self.cap_rows: Dict[str, Adw.ActionRow] = {}
        self.uncap_buttons: Dict[str, Gtk.Button] = {}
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
        self.page.add(self.group)
        self.page.add(self.blocked)
        self.page.add(self.limits)
        self.page.add(self.caps)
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
        own_caps = device_caps(data) if data else None
        caps = {mac: mb for mac, mb in (own_caps or {}).items() if mac not in connected}
        if not hotspot and not blocked and not limits and not caps:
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
            self._sync_caps(caps)
            return
        if not clients and not blocked and not limits and not caps:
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
        self._sync_rows(clients, can_block, own_caps, config.get("data_cap") if config else None)
        self._sync_blocked(blocked)
        self._sync_limits(limits)
        self._sync_caps(caps)

    def _sync_rows(
        self,
        clients: List[ClientJson],
        can_block: bool,
        caps: Optional[Mapping[str, int]] = None,
        profile_cap: Optional[int] = None,
    ) -> None:
        seen = set()
        for client in clients:
            mac = client["mac"]
            seen.add(mac)
            if mac not in self.rows:
                self.rows[mac] = ClientRow(self, mac)
                self.group.add(self.rows[mac].widget)
            self.rows[mac].update_cap(caps, profile_cap)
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

    def _sync_limits(self, limits: Mapping[str, int]) -> None:
        texts = {mac: f"Limited to {format_rate(kbps)}" for mac, kbps in limits.items()}
        backend = self.window.backend
        self._sync_saved(self.limits, self.limit_rows, self.unlimit_buttons, texts, "Remove limit", backend.unlimit)

    def _sync_caps(self, caps: Mapping[str, int]) -> None:
        texts = {mac: units.megabytes(mb) if mb else "No data cap" for mac, mb in caps.items()}
        backend = self.window.backend
        self._sync_saved(
            self.caps, self.cap_rows, self.uncap_buttons, texts, "Remove cap", lambda mac: backend.cap(mac, "")
        )

    def _sync_saved(
        self,
        group: Adw.PreferencesGroup,
        rows: Dict[str, Adw.ActionRow],
        buttons: Dict[str, Gtk.Button],
        texts: Mapping[str, str],
        label: str,
        remove: Callable[[str], Result],
    ) -> None:
        """A row in ``group`` per device of ``texts`` (MAC -> what is saved for it), with a button to ``remove`` it."""
        for mac in list(rows):
            if mac not in texts:
                group.remove(rows.pop(mac))
                buttons.pop(mac, None)
        for mac, text in texts.items():
            if mac not in rows:
                row = Adw.ActionRow()
                button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _b, m=mac: self.window.run_privileged(lambda: remove(m)))
                row.add_suffix(button)
                rows[mac] = row
                buttons[mac] = button
                group.add(row)
            title, named_mac = saved_device(mac, self._names)
            rows[mac].set_title(esc(title))
            rows[mac].set_subtitle(esc(f"{named_mac} · {text}" if named_mac else text))
        group.set_visible(bool(rows))
