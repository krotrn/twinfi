"""Devices tab: the connected devices, each opening its own page, and what is saved for others."""

from __future__ import annotations

from typing import Callable, Collection, Dict, List, Mapping, NamedTuple, Optional

from gi.repository import Adw, Gtk, Pango

from twinfi_cli import units
from twinfi_cli.schema import ClientJson, Detect, Status

from ..backend import Result
from ..compat import describe, esc
from ..helpers import (
    Badge,
    Speed,
    addresses_saved,
    busiest_device,
    client_address,
    client_badges,
    client_title,
    client_usage,
    data_cap_value,
    device_caps,
    device_icon,
    device_speed,
    downtime_text,
    downtimes,
    format_rate,
    guest_passes,
    paused_devices,
    saved_device,
    screen_time_value,
    screen_times,
    signal_icon,
    site_titles,
    sites_saved,
)
from ..protocols import Window
from .device import DevicePage
from .widgets import Badges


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


class Saved(NamedTuple):
    """What is saved for a device: in words, and as the CLI takes it."""

    text: str
    value: str


class SavedGroup:
    """A row per device that something is saved for, with a button to ``remove`` it. ``restore``
    puts back the value that was there, for Undo."""

    def __init__(
        self,
        window: Window,
        title: str,
        about: str,
        label: str,
        remove: Callable[[str], Result],
        restore: Optional[Callable[[str, str], Result]] = None,
    ):
        self.window, self.label, self.remove, self.restore = window, label, remove, restore
        self.group = Adw.PreferencesGroup(title=title, description=about)
        self.rows: Dict[str, Adw.ActionRow] = {}
        self.buttons: Dict[str, Gtk.Button] = {}
        self._saved: Mapping[str, Saved] = {}

    def sync(self, saved: Mapping[str, Saved], names: Mapping[str, str]) -> None:
        self._saved = saved
        for mac in list(self.rows):
            if mac not in saved:
                self.group.remove(self.rows.pop(mac))
                self.buttons.pop(mac, None)
        for mac, (text, _) in saved.items():
            if mac not in self.rows:
                self._add(mac)
            title, named_mac = saved_device(mac, names)
            self.rows[mac].set_title(esc(title))
            self.rows[mac].set_subtitle(esc(f"{named_mac} · {text}" if named_mac else text))
            describe(self.buttons[mac], f"{self.label} for {title}")
        self.group.set_visible(bool(self.rows))

    def _add(self, mac: str) -> None:
        row = Adw.ActionRow()
        button = Gtk.Button(label=self.label, valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._remove(mac))
        row.add_suffix(button)
        self.rows[mac], self.buttons[mac] = row, button
        self.group.add(row)

    def _remove(self, mac: str) -> None:
        restore, value = self.restore, self._saved[mac].value
        self.window.run_privileged(
            self.buttons[mac],
            lambda: self.remove(mac),
            undo=(lambda: restore(mac, value)) if restore is not None else None,
        )


class ClientsPage:
    def __init__(self, window: Window):
        self.window = window
        self.rows: Dict[str, ClientRow] = {}
        self.blocked_rows: Dict[str, Adw.ActionRow] = {}
        self.unblock_buttons: Dict[str, Gtk.Button] = {}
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
        self._build_saved()
        self.page.add(self.group)
        self.page.add(self.blocked)
        for saved in self.saved:
            self.page.add(saved.group)
        self.widget.add_named(self.page, "list")
        self.device = DevicePage(window, self.show_list)
        self.widget.add_named(self.device.widget, "device")
        self._list = "empty"  # what the tab shows while no device is open: "empty" or "list"

    def _build_saved(self) -> None:
        """What is saved for devices that aren't connected, with a button to remove it."""
        backend = self.window.backend
        self.paused = SavedGroup(
            self.window,
            "Paused devices",
            "They have no internet when they join, until resumed.",
            "Resume",
            backend.resume,
            lambda mac, _saved: backend.pause(mac),
        )
        self.downtimes = SavedGroup(
            self.window,
            "Downtime",
            "Devices that aren't connected; they have no internet at these times.",
            "Remove downtime",
            lambda mac: backend.downtime(mac, "off", ""),
            lambda mac, when: backend.downtime(mac, *when.split(" ", 1)),
        )
        self.screen_times = SavedGroup(
            self.window,
            "Screen time",
            "Devices that aren't connected, and how long they have internet each day.",
            "Remove screen time",
            lambda mac: backend.screen_time(mac, "off"),
            backend.screen_time,
        )
        self.limits = SavedGroup(
            self.window,
            "Speed limits",
            "Saved for devices that aren't connected; they apply when they join.",
            "Remove limit",
            backend.unlimit,
            lambda mac, kbps: backend.limit(mac, int(kbps)),
        )
        self.caps = SavedGroup(
            self.window,
            "Data caps",
            "Devices with a cap of their own that aren't connected.",
            "Remove cap",
            lambda mac: backend.cap(mac, ""),
            backend.cap,
        )
        self.passes = SavedGroup(
            self.window,
            "Guest passes",
            "Devices that aren't connected; they may join until the time given.",
            "Call off",
            lambda mac: backend.guest(mac, "off"),
        )
        self.sites = SavedGroup(
            self.window,
            "Blocked sites",
            "For devices that aren't connected.",
            "Unblock All",
            lambda mac: backend.unblock_site("all", mac),
            lambda mac, chosen: backend.block_sites(chosen.split(), mac),
        )
        self.addresses = SavedGroup(
            self.window,
            "Fixed addresses and ports",
            "Of devices that aren't connected.",
            "Remove",
            lambda mac: backend.fix_address(mac, False),
        )
        times = (self.paused, self.screen_times, self.downtimes)
        self.saved = (*times, self.limits, self.caps, self.passes, self.sites, self.addresses)

    # ── one device's page ─────────────────────────────────────────────────────

    def open_device(self, mac: str) -> None:
        """Open the page of a connected device; the list if it left."""
        data = self.window.data
        client = next((client for client in data["clients"] if client["mac"] == mac), None) if data else None
        if data and client:
            self.widget.set_visible_child_name("device")
            self.device.open(client, data)
        else:
            self.show_list()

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
        self._names = (config.get("device_names") if config else None) or {}
        own_caps = (device_caps(data) if data else None) or {}
        passes = (guest_passes(data) if data else None) or {}
        self._sync_saved(data, {c["mac"] for c in clients}, own_caps, passes, blocked)
        self._sync_blocked(blocked)
        self._sync_rows(clients, own_caps, passes)

        off, waiting = "network-wireless-offline-symbolic", "network-wireless-hotspot-symbolic"
        if clients or blocked or any(saved.rows for saved in self.saved):
            self._show("list")
        elif hotspot:
            self.empty.set_title("No devices yet")
            self.empty.set_description(
                f"Join “{esc(hotspot['ssid'])}” from another device, or use Share on the Hotspot tab."
            )
            self._show("empty")
        else:
            self.empty.set_title("Hotspot is off")
            self.empty.set_description("Devices that join your hotspot appear here.")
            self._show("empty")
        self.empty.set_icon_name(waiting if hotspot else off)

    def _sync_saved(
        self,
        data: Optional[Status],
        connected: Collection[str],
        caps: Mapping[str, int],
        passes: Mapping[str, str],
        blocked: Collection[str],
    ) -> None:
        """What is saved for the devices that aren't ``connected``; theirs shows in their rows."""
        limits = (data["config"]["client_limits"] if data else None) or {}
        paused = (paused_devices(data) if data else None) or []
        times = (downtimes(data) if data else None) or {}
        chosen = sites_saved(data) if data else {}
        lengths = (screen_times(data) if data else None) or {}
        for group, saved in (
            (self.paused, {mac: Saved("Paused", "") for mac in paused}),
            (self.downtimes, {mac: Saved(downtime_text(when), when) for mac, when in times.items()}),
            (
                self.screen_times,
                {mac: Saved(f"{units.duration(m * 60)} a day", screen_time_value(m)) for mac, m in lengths.items()},
            ),
            (self.sites, {m: Saved(site_titles(each), " ".join(each)) for m, each in chosen.items()}),
            (self.addresses, {m: Saved(text, "") for m, text in (addresses_saved(data) if data else {}).items()}),
            (self.limits, {mac: Saved(f"Limited to {format_rate(k)}", str(k)) for mac, k in limits.items()}),
            (
                self.caps,
                {m: Saved(units.megabytes(mb) if mb else "No data cap", data_cap_value(mb)) for m, mb in caps.items()},
            ),
            (
                self.passes,
                {m: Saved(f"Until {units.moment(ends)}", ends) for m, ends in passes.items() if m not in blocked},
            ),
        ):
            group.sync({mac: each for mac, each in saved.items() if mac not in connected}, self._names)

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
                    "clicked", lambda b, m=mac: self.window.run_privileged(b, lambda: self.window.backend.unblock(m))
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
