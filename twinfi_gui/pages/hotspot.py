"""Hotspot tab: status card, the hotspot in numbers, sharing, technical details, quick options."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli.schema import Detect, Status, StatusConfig

from ..compat import copy_to_clipboard, esc, switch_row
from ..helpers import stat_tiles, status_card, uplink
from ..protocols import Window


class HotspotPage:
    def __init__(self, window: Window):
        self.window = window
        self._updating = False
        self._profiles: List[str] = []
        self.widget = Adw.PreferencesPage()
        self._build_card()
        self._build_details()
        self._build_why()
        self._build_options()

    def _build_card(self) -> None:
        """What runs, and the Start/Stop button; under it, the hotspot in numbers."""
        self.card = Gtk.Box(spacing=20)  # a row; a column in a narrow window (compat.app_layout)
        self.card.add_css_class("card")
        self.card.add_css_class("status-card")
        self.icon = Gtk.Image(pixel_size=40, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.icon.add_css_class("status-icon")
        self.badge = Gtk.Label(halign=Gtk.Align.START)
        self.badge.add_css_class("badge")
        # Any character may end a line: a network name can be 32 of them without a space.
        self.title = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0)
        self.title.add_css_class("title-2")
        self.subtitle = Gtk.Label(wrap=True, xalign=0)
        self.subtitle.add_css_class("dim-label")
        self.note = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True, valign=Gtk.Align.CENTER)
        for w in (self.badge, self.title, self.subtitle, self.note):
            text.append(w)
        self.toggle = Gtk.Button(valign=Gtk.Align.CENTER)
        self.toggle.add_css_class("pill")
        self.toggle.connect("clicked", lambda *_: self.toggle_hotspot())
        for part in (self.icon, text, self.toggle):
            self.card.append(part)
        group = Adw.PreferencesGroup()
        group.add(self.card)
        self.widget.add(group)

        self.tiles = Gtk.FlowBox(
            homogeneous=True,
            min_children_per_line=2,
            max_children_per_line=4,
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=12,
            row_spacing=12,
        )
        self.tiles.add_css_class("stat-tiles")
        self.tile_values: Dict[str, Gtk.Label] = {}
        self.tile_group = Adw.PreferencesGroup()
        self.tile_group.add(self.tiles)
        self.widget.add(self.tile_group)

    def _add_tile(self, label: str) -> None:
        value = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        value.add_css_class("title-3")
        value.add_css_class("numeric")
        name = Gtk.Label(label=label, xalign=0)
        name.add_css_class("dim-label")
        name.add_css_class("caption")
        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tile.add_css_class("card")
        tile.add_css_class("stat-tile")
        tile.append(name)
        tile.append(value)
        self.tiles.append(Gtk.FlowBoxChild(child=tile, focusable=False))
        self.tile_values[label] = value

    def _build_details(self) -> None:
        """Joining and the technical details, shown while the hotspot runs."""
        self.details = Adw.PreferencesGroup(title="Connection")
        self.ssid_row = Adw.ActionRow(title="Network name")
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Copy name")
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", lambda *_: self._copy_ssid())
        self.ssid_row.add_suffix(copy_btn)
        self.share_row = Adw.ActionRow(title="Share", subtitle="Show a QR code and the password")
        share_btn = Gtk.Button(label="Share…", valign=Gtk.Align.CENTER)
        share_btn.connect("clicked", lambda *_: self.window.share())
        self.share_row.add_suffix(share_btn)
        self.share_row.set_activatable_widget(share_btn)
        technical = Adw.ExpanderRow(title="Technical details")
        self.channel_row = Adw.ActionRow(title="Channel")
        self.iface_row = Adw.ActionRow(title="Interface")
        self.addr_row = Adw.ActionRow(title="Addresses")
        technical.add_row(self.channel_row)
        technical.add_row(self.iface_row)
        technical.add_row(self.addr_row)
        for row in (self.ssid_row, self.share_row, technical):
            self.details.add(row)
        self.widget.add(self.details)

    def _build_why(self) -> None:
        """Why it runs this way, shown while the hotspot runs."""
        self.why = Adw.PreferencesGroup(
            title="Why it runs this way",
            description="What twinfi chose, and any setting it couldn't follow. Also in /var/log/twinfi.log.",
        )
        self.why_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_bottom=6)
        self.why.add(self.why_box)
        self.widget.add(self.why)
        self._notes: List[str] = []

    def _build_options(self) -> None:
        """Profile and start options, shown while the hotspot is off."""
        self.options = Adw.PreferencesGroup(title="Options")
        self.profile_row = Adw.ComboRow(title="Profile", subtitle="Network name and password to use")
        self.profile_model = Gtk.StringList()
        self.profile_row.set_model(self.profile_model)
        self.profile_row.connect("notify::selected", self._on_profile_selected)
        self.allow_row, self.allow_switch = switch_row(
            "Allow disconnecting Wi-Fi",
            "Only for cards that can't host while connected. Wi-Fi drops while the hotspot runs.",
        )
        self.options.add(self.profile_row)
        self.options.add(self.allow_row)
        self.widget.add(self.options)

    # ── updates ───────────────────────────────────────────────────────────────

    def update(self, data: Optional[Status], detect: Optional[Detect]) -> None:
        hotspot = data.get("hotspot") if data else None
        self.show_card(data, self.window.busy)
        self._update_tiles(data)
        self._update_note(data, detect)
        self._update_why((hotspot.get("notes") if hotspot else None) or [])
        self.details.set_visible(bool(hotspot))
        self.options.set_visible(bool(data) and not hotspot)
        if hotspot:
            self.ssid_row.set_subtitle(esc(hotspot["ssid"]))
            self.channel_row.set_subtitle(str(hotspot["channel"]))
            self.iface_row.set_subtitle(esc(f"{hotspot['ap_interface']} ({hotspot['method']})"))
            self.addr_row.set_visible(bool(hotspot.get("subnet")))
            self.addr_row.set_subtitle(esc(hotspot.get("subnet") or ""))
        self._update_profiles(data.get("config") if data else None)

        cap = detect.get("capability") if detect else None
        self.allow_row.set_visible(not cap or not cap.get("ap_sta"))
        has_options = self.profile_row.get_visible() or self.allow_row.get_visible()
        self.options.set_visible(bool(data) and not hotspot and has_options)

    def show_card(self, data: Optional[Status], busy: bool) -> None:
        """The card for ``data``, with the button off while an action runs (``busy``)."""
        on = bool(data and data["hotspot"])
        card = status_card(data, busy)
        self.icon.set_from_icon_name(card.icon)
        (self.icon.add_css_class if on else self.icon.remove_css_class)("success")
        self.title.set_label(card.title)
        self.subtitle.set_label(card.subtitle)
        self.subtitle.set_visible(bool(card.subtitle))
        self.badge.set_label(card.badge.text)
        for style in ("success", "warning"):
            (self.badge.add_css_class if style == card.badge.style else self.badge.remove_css_class)(style)
        for style in ("suggested-action", "destructive-action"):
            self.toggle.remove_css_class(style)
        if not data:
            self.toggle.set_label("Try Again")
        else:
            self.toggle.set_label("Stop Hotspot" if on else "Start Hotspot")
            self.toggle.add_css_class("destructive-action" if on else "suggested-action")
        self.toggle.set_sensitive(not busy)

    def _update_tiles(self, data: Optional[Status]) -> None:
        tiles = stat_tiles(data, datetime.now(timezone.utc))
        self.tile_group.set_visible(bool(tiles))
        for tile in tiles:
            if tile.label not in self.tile_values:
                self._add_tile(tile.label)
            self.tile_values[tile.label].set_label(tile.value)

    def _update_why(self, notes: List[str]) -> None:
        self.why.set_visible(bool(notes))
        if notes == self._notes:
            return
        self._notes = list(notes)
        child = self.why_box.get_first_child()
        while child is not None:
            self.why_box.remove(child)
            child = self.why_box.get_first_child()
        for note in notes:
            label = Gtk.Label(label=note, xalign=0, wrap=True, selectable=True)
            self.why_box.append(label)

    def _update_note(self, data: Optional[Status], detect: Optional[Detect]) -> None:
        for cls in ("success", "warning", "dim-label"):
            self.note.remove_css_class(cls)
        text, cls = "", "dim-label"
        hotspot = data.get("hotspot") if data else None
        verdict = detect.get("verdict") if detect else None
        if data and hotspot:
            ssid = uplink(data)
            if ssid:
                text, cls = f"Still connected to {ssid}", "success"
            elif hotspot.get("method") == "nmcli-single":
                text, cls = "Wi-Fi is disconnected while the hotspot runs", "warning"
        elif data and data.get("stale"):
            text, cls = "The last hotspot stopped unexpectedly. Starting again cleans it up.", "warning"
        elif verdict and verdict.get("mode") == "single":
            text, cls = "This Wi-Fi card can't host and stay connected at the same time.", "warning"
        self.note.set_label(text)
        self.note.add_css_class(cls)
        self.note.set_visible(bool(text))

    def _update_profiles(self, config: Optional[StatusConfig]) -> None:
        names = (config.get("profiles") if config else None) or []
        active = config.get("active_profile") if config else None
        self._updating = True
        try:
            if names != self._profiles:
                self.profile_model.splice(0, self.profile_model.get_n_items(), names)
                self._profiles = list(names)
            if active in names:
                self.profile_row.set_selected(names.index(active))
            self.profile_row.set_visible(len(names) > 1)
        finally:
            self._updating = False

    # ── actions ───────────────────────────────────────────────────────────────

    def toggle_hotspot(self) -> None:
        data = self.window.data
        if not data:
            self.window.refresh()
        elif data.get("hotspot"):
            self.window.run_privileged(self.window.backend.stop)
        else:
            allow = self.allow_switch.get_active()
            self.window.run_privileged(lambda: self.window.backend.start(allow_disconnect=allow))

    def _on_profile_selected(self, *_: object) -> None:
        if self._updating:
            return
        index = self.profile_row.get_selected()
        if 0 <= index < len(self._profiles):
            name = self._profiles[index]
            config = self.window.data.get("config") if self.window.data else None
            if not config or name != config.get("active_profile"):
                self.window.run_privileged(lambda: self.window.backend.use_profile(name))

    def _copy_ssid(self) -> None:
        hotspot = self.window.data.get("hotspot") if self.window.data else None
        if hotspot and hotspot.get("ssid"):
            copy_to_clipboard(self.widget, hotspot["ssid"])
            self.window.toast("Network name copied.")
