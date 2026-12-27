"""Settings tab: network settings, profiles, the schedule, start at boot and login, and the hardware report."""

from __future__ import annotations

from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple, TypeVar

from gi.repository import Adw, Gtk

from twinfi_cli.schema import AutostartJson, Detect, ScheduleJson, Status

from ..compat import EntryField, Toggle, button_row, describe, esc, switch_row
from ..helpers import (
    AUTOSTART_INITS,
    BANDS,
    DATA_CAP_PERIOD,
    METERED,
    METHODS,
    NEWS,
    SECURITY,
    TOTAL_CAP_ACTION,
    WIDTHS,
    Choices,
    NetworkForm,
    capability_rows,
    channel_options,
    data_cap_options,
    data_cap_value,
    deletable_profiles,
    idle_stop_options,
    idle_stop_value,
    ipv6_note,
    load_gui_prefs,
    login_entry_path,
    parse_macs,
    save_gui_prefs,
    schedule_day_options,
    schedule_text,
    schedule_window,
    security_note,
    set_login_start,
    total_cap_options,
    with_news,
)
from ..protocols import Window
from .backup import BackupPage
from .groups import GroupsPage
from .guest import GuestPage
from .people import PeoplePage
from .phones import PhonesPage
from .sites import SitesPage
from .vpn import VpnPage
from .widgets import back_button, back_on_keys

T = TypeVar("T")


class Part(NamedTuple):
    """A page of the Settings tab, opened from its list."""

    name: str
    title: str
    about: str
    icon: str
    keys: Tuple[str, ...] = ()  # the profile's settings its Save button saves


PARTS = (
    Part(
        "network",
        "Network",
        "Name, password and security",
        "network-wireless-symbolic",
        ("ssid", "security", "hidden"),
    ),
    Part(
        "radio",
        "Radio",
        "Band, channel, speed, method and IPv6",
        "network-cellular-signal-excellent-symbolic",
        ("band", "channel", "width", "method", "interface", "ipv6"),
    ),
    Part(
        "limits",
        "Access and limits",
        "Who may join, data caps, stopping when unused",
        "system-users-symbolic",
        (
            "allowed_macs",
            "isolate",
            "metered",
            "idle_stop",
            "data_cap",
            "total_cap",
            "total_cap_action",
            "data_cap_period",
        ),
    ),
    Part("groups", "Groups", "Limits for several devices at once", "computer-symbolic"),
    Part("people", "People", "A password of their own for each person", "dialog-password-symbolic"),
    Part("guest", "Guest network", "A second network, apart from your devices", "security-high-symbolic"),
    Part("phone", "Control from a phone", "Pause, block and add guests from your phone", "phone-symbolic"),
    Part("vpn", "VPN", "Send devices through a VPN, or not at all", "network-vpn-symbolic"),
    Part("sites", "Blocked sites", "Ads, sites and apps no device can use", "action-unavailable-symbolic"),
    Part("profiles", "Profiles", "Create and delete sets of settings", "view-list-symbolic"),
    Part("backup", "Backup", "Save every setting to a file, or put one back", "document-save-symbolic"),
    Part("schedule", "Schedule", "Start and stop at set times", "alarm-symbolic"),
    Part("startup", "Startup and notifications", "Start at boot, password, tray, device news", "system-run-symbolic"),
    Part("hardware", "Hardware", "What your Wi-Fi card can do", "computer-symbolic"),
)
SAVED = "Saved to the active profile. If a change needs a restart of the hotspot, the app offers it."
UNSAVED = "Changes not saved"
SCHEDULE_KEYS = ("schedule_on", "schedule_off", "schedule_days")


class SettingsPage:
    def __init__(self, window: Window):
        self.window = window
        self._synced: Dict[str, object] = {}
        self._not_offered: Set[str] = set()  # settings saved with a value the app has no choice for
        self._autostart: Optional[AutostartJson] = None  # from the last status, for unwatched_note
        self._ifaces: List[str] = []
        self._updating = False
        self._hw_rows: List[Adw.ActionRow] = []
        self._deletable: List[str] = []
        self.widget = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.pages: Dict[str, Adw.PreferencesPage] = {}
        self.part_rows: Dict[str, Adw.ActionRow] = {}
        self.save_buttons: Dict[str, Gtk.Widget] = {}
        self._build_list()
        self._build_network()
        self.sites = SitesPage(window)
        for group in self.sites.groups:
            self.pages["sites"].add(group)
        self.device_groups = GroupsPage(window)
        for group in self.device_groups.groups:
            self.pages["groups"].add(group)
        self.people = PeoplePage(window)
        for group in self.people.groups:
            self.pages["people"].add(group)
        self.guest = GuestPage(window)
        for group in self.guest.groups:
            self.pages["guest"].add(group)
        self.phones = PhonesPage(window)
        for group in self.phones.groups:
            self.pages["phone"].add(group)
        self.vpn = VpnPage(window)
        for group in self.vpn.groups:
            self.pages["vpn"].add(group)
        self.backup = BackupPage(window)
        for group in self.backup.groups:
            self.pages["backup"].add(group)
        self._build_profiles()
        self._build_schedule()
        self._build_startup()
        self._build_notifications()
        self._build_hardware()

    def _build_list(self) -> None:
        """The list of pages, and each page with the way back."""
        menu, group = Adw.PreferencesPage(), Adw.PreferencesGroup()
        menu.add(group)
        self.widget.add_named(menu, "list")
        for part in PARTS:
            row = Adw.ActionRow(title=part.title, subtitle=part.about, activatable=True)
            row.add_prefix(Gtk.Image(icon_name=part.icon))
            arrow = Gtk.Image(icon_name="go-next-symbolic")
            arrow.add_css_class("dim-label")
            row.add_suffix(arrow)
            row.connect("activated", lambda _row, name=part.name: self.open(name))
            group.add(row)
            page, top = Adw.PreferencesPage(), Adw.PreferencesGroup()
            top.add(back_button("Settings", self.show_list))
            page.add(top)
            back_on_keys(page, self.show_list)
            self.widget.add_named(page, part.name)
            self.part_rows[part.name], self.pages[part.name] = row, page

    def open(self, name: str) -> None:
        """Show the page called ``name`` (see PARTS)."""
        self.widget.set_visible_child_name(name)
        self.pages[name].child_focus(Gtk.DirectionType.TAB_FORWARD)
        if name == "phone":
            self.phones.load()

    def show_list(self) -> None:
        """Back to the list, at the row of the page left."""
        left = self.part_rows.get(self.widget.get_visible_child_name() or "")
        self.widget.set_visible_child_name("list")
        if left is not None:
            left.grab_focus()

    def _add_saved(self, name: str, title: str, description: str, rows: Sequence[Gtk.Widget]) -> None:
        """A group of the profile's settings on page ``name``, with a button that saves them."""
        group = Adw.PreferencesGroup(title=title, description=description)
        save_row, save = button_row("Save", lambda: self._on_save(name), style="suggested-action")
        for row in (*rows, save_row):
            group.add(row)
        self.save_buttons[name] = save
        self.pages[name].add(group)

    def _build_network(self) -> None:
        """The active profile's settings, on three pages."""
        self.ssid = EntryField("Network name")
        self.password = EntryField("New password", password=True)
        self.new_password_row, self.new_password = button_row(
            "New Random Password", self._on_generate_password, subtitle="Replace the password with a random one"
        )
        self.band = Adw.ComboRow(title="Band")
        self.band.set_model(Gtk.StringList.new(BANDS.labels))
        self.band.set_subtitle("If not tied to your Wi-Fi's channel")
        self.band.connect("notify::selected", lambda *_: self._fill_channels())
        self.channel = Adw.ComboRow(title="Channel", subtitle="Used when the hotspot has a channel of its own")
        self.channel_model = Gtk.StringList()
        self.channel.set_model(self.channel_model)
        self._channels: Choices = channel_options("auto")
        self._fill_channels()
        self.speed = Adw.ComboRow(title="Speed")
        self.speed.set_model(Gtk.StringList.new(WIDTHS.labels))
        self.speed.connect("notify::selected", lambda *_: self._describe_speed())
        self._describe_speed()
        self.security = Adw.ComboRow(title="Security")
        self.security.set_model(Gtk.StringList.new(SECURITY.labels))
        self.security.connect("notify::selected", lambda *_: self._describe_security())
        self.metered = Adw.ComboRow(title="Metered connection")
        self.metered.set_model(Gtk.StringList.new(METERED.labels))
        self.metered.connect("notify::selected", lambda *_: self._describe_metered())
        self._describe_metered()
        self.method = Adw.ComboRow(title="Method")
        self.method.set_model(Gtk.StringList.new(METHODS.labels))
        self.method.connect("notify::selected", self._on_method_selected)
        self._describe_method()
        self._describe_security()
        self.iface = Adw.ComboRow(title="Wi-Fi interface")
        self.iface_model = Gtk.StringList.new(["Automatic"])
        self.iface.set_model(self.iface_model)
        self.hidden_row, self.hidden = switch_row(
            "Hide network name", "Devices must type the name to join; the QR code still works"
        )
        self.isolate_row, self.isolate = switch_row(
            "Keep devices apart",
            "Devices reach the internet but not each other; needs hostapd or NetworkManager 1.28",
        )
        self.ipv6_row, self.ipv6 = switch_row("IPv6")
        self._describe_ipv6()
        self._build_watched_rows()
        # Comma-separated MACs; empty: anyone with the password. Needs hostapd mode.
        self.allowed = EntryField("Only these devices may join (MAC addresses)")
        keep = "Leave the password empty to keep it. "
        network = (self.ssid.widget, self.password.widget, self.new_password_row, self.security, self.hidden_row)
        self._add_saved("network", "Network", keep + SAVED, network)
        radio = (self.band, self.channel, self.speed, self.method, self.iface, self.ipv6_row)
        self._add_saved("radio", "Radio", SAVED, radio)
        limits = (
            self.allowed.widget,
            self.isolate_row,
            self.metered,
            self.idle_stop,
            self.data_cap,
            self.total_cap,
            self.total_action,
            self.cap_period,
        )
        self._add_saved("limits", "Access and limits", SAVED, limits)
        self._watch_changes()

    def _watch_changes(self) -> None:
        """Offer Save only once something differs from what is saved."""
        self._fields: Dict[str, Callable[[], object]] = {
            "ssid": self.ssid.get_text,
            "allowed_macs": self.allowed.get_text,
            "band": self.band.get_selected,
            "channel": self.channel.get_selected,
            "width": self.speed.get_selected,
            "security": self.security.get_selected,
            "metered": self.metered.get_selected,
            "method": self.method.get_selected,
            "interface": self.iface.get_selected,
            "idle_stop": self.idle_stop.get_selected,
            "data_cap": self.data_cap.get_selected,
            "data_cap_period": self.cap_period.get_selected,
            "total_cap": self.total_cap.get_selected,
            "total_cap_action": self.total_action.get_selected,
            "hidden": self.hidden.get_active,
            "isolate": self.isolate.get_active,
            "ipv6": self.ipv6.get_active,
        }
        for entry in (self.ssid, self.password, self.allowed):
            entry.on_change(self._offer_save)
        for combo in (
            self.band,
            self.channel,
            self.speed,
            self.security,
            self.metered,
            self.method,
            self.iface,
            self.idle_stop,
            self.data_cap,
            self.cap_period,
            self.total_cap,
            self.total_action,
        ):
            combo.connect("notify::selected", lambda *_: self._offer_save())
        for toggle in (self.hidden, self.isolate, self.ipv6):
            toggle.connect("notify::active", lambda *_: self._offer_save())
        self._offer_save()

    def _offer_save(self) -> None:
        for part in PARTS:
            if not part.keys:
                continue
            changed = any(key in self._synced and self._fields[key]() != self._synced[key] for key in part.keys)
            changed = changed or (part.name == "network" and bool(self.password.get_text()))
            replaceable = not self._not_offered.isdisjoint(part.keys)  # what is shown instead can be saved
            self.save_buttons[part.name].set_sensitive(changed or replaceable)
            self.part_rows[part.name].set_subtitle(UNSAVED if changed else part.about)

    def _build_watched_rows(self) -> None:
        """The settings the watcher follows: when to stop, and how much each device may use."""
        self.idle_stop = Adw.ComboRow(title="Stop when unused")
        self._idle_choices = idle_stop_options(None)
        self.idle_stop_model = Gtk.StringList.new(self._idle_choices.labels)
        self.idle_stop.set_model(self.idle_stop_model)
        self.idle_stop.connect("notify::selected", lambda *_: self._describe_idle_stop())
        self._describe_idle_stop()
        self.data_cap = Adw.ComboRow(title="Data cap per device")
        self._cap_choices = data_cap_options(None)
        self.data_cap_model = Gtk.StringList.new(self._cap_choices.labels)
        self.data_cap.set_model(self.data_cap_model)
        self.data_cap.connect("notify::selected", lambda *_: self._describe_data_cap())
        self.total_cap = Adw.ComboRow(title="Data cap for the hotspot")
        self._total_choices = total_cap_options(None)
        self.total_cap_model = Gtk.StringList.new(self._total_choices.labels)
        self.total_cap.set_model(self.total_cap_model)
        self.total_cap.connect("notify::selected", lambda *_: self._describe_data_cap())
        self.total_action = Adw.ComboRow(title="When it is used up")
        self.total_action.set_model(Gtk.StringList.new(TOTAL_CAP_ACTION.labels))
        self.total_action.connect("notify::selected", lambda *_: self._describe_data_cap())
        self.cap_period = Adw.ComboRow(title="Data cap lasts")
        self.cap_period.set_model(Gtk.StringList.new(DATA_CAP_PERIOD.labels))
        self.cap_period.connect("notify::selected", lambda *_: self._describe_cap_period())
        self._describe_data_cap()
        self._describe_cap_period()

    def _build_profiles(self) -> None:
        """Creating and deleting profiles."""
        profiles = Adw.PreferencesGroup(title="Profiles", description="Switch profiles on the Hotspot tab.")
        self.new_profile = EntryField("New profile name")
        create_row, self.create = button_row(
            "Create Profile", self._on_create_profile, subtitle="Copy the active profile"
        )
        profiles.add(self.new_profile.widget)
        profiles.add(create_row)
        self.delete_row = Adw.ComboRow(title="Delete a profile", subtitle="Not the active or default one")
        self.delete_model = Gtk.StringList()
        self.delete_row.set_model(self.delete_model)
        self.delete_btn = Gtk.Button(label="Delete", valign=Gtk.Align.CENTER)
        self.delete_btn.add_css_class("destructive-action")
        self.delete_btn.connect("clicked", lambda *_: self._on_delete_profile())
        self.delete_row.add_suffix(self.delete_btn)
        self.delete_row.connect("notify::selected", lambda *_: self._disarm_delete())
        self._delete_armed: Optional[str] = None  # the profile a second click deletes
        self.delete_row.set_visible(False)
        profiles.add(self.delete_row)
        self.pages["profiles"].add(profiles)

    def _build_notifications(self) -> None:
        group = Adw.PreferencesGroup(title="Notifications")
        self.news = Adw.ComboRow(title="Device news", subtitle="And whose data cap or screen time runs out")
        self.news.set_model(Gtk.StringList.new(NEWS.labels))
        self.news.set_selected(NEWS.values.index(self.window.news))
        self.news.connect("notify::selected", self._on_news)
        group.add(self.news)
        self.pages["startup"].add(group)

    def _build_schedule(self) -> None:
        """Starting and stopping the hotspot at set times."""
        self.schedule = Adw.PreferencesGroup(title="Schedule")
        self.schedule_row = Adw.ActionRow(title=schedule_text(None))
        self.schedule_remove = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER, visible=False)
        self.schedule_remove.connect("clicked", lambda *_: self._on_remove_schedule())
        self.schedule_row.add_suffix(self.schedule_remove)
        self.schedule_on = EntryField("Start at (HH:MM)")
        self.schedule_off = EntryField("Stop at (HH:MM)")
        self.schedule_on.set_text("08:00")
        self.schedule_off.set_text("23:00")
        self.schedule_days = Adw.ComboRow(title="Days")
        self._schedule_days = schedule_day_options("daily")
        self.schedule_days_model = Gtk.StringList.new(self._schedule_days.labels)
        self.schedule_days.set_model(self.schedule_days_model)
        set_row, self.set_schedule = button_row(
            "Set Schedule", self._on_set_schedule, subtitle="Start and stop at these times"
        )
        for row in (
            self.schedule_row,
            self.schedule_on.widget,
            self.schedule_off.widget,
            self.schedule_days,
            set_row,
        ):
            self.schedule.add(row)
        self.pages["schedule"].add(self.schedule)

    def _build_startup(self) -> None:
        """Start at boot, at login, and the tray icon."""
        startup = Adw.PreferencesGroup(title="Startup")
        self.autostart_row, self.autostart = switch_row(
            "Start automatically", "Start at boot and recover after sleep and Wi-Fi changes"
        )
        self.autostart.connect("notify::active", self._on_autostart)
        startup.add(self.autostart_row)
        self.no_password_row, self.no_password = switch_row(
            "Everyday actions without a password",
            "Start, stop, pause, block, limits, VPN on or off. Settings still ask",
        )
        self.no_password.connect("notify::active", self._on_no_password)
        startup.add(self.no_password_row)
        self.login_row, self.login = switch_row(
            "Show in the tray at login", "Open this app in the system tray when you log in"
        )
        self.login.set_active(login_entry_path().exists())
        self.login.connect("notify::active", self._on_login_start)
        startup.add(self.login_row)
        self.tray_hide_row, self.tray_hide = switch_row(
            "Hide tray icon while the hotspot is off",
            "The panel may tuck it away; some, like waybar, hide it completely",
        )
        self.tray_hide.set_active(bool(load_gui_prefs().get("tray_hide_when_off")))
        self.tray_hide.connect("notify::active", self._on_tray_hide)
        startup.add(self.tray_hide_row)
        self.pages["startup"].add(startup)

    def _build_hardware(self) -> None:
        """The Wi-Fi card's capabilities and USB adapters."""
        self.hardware = Adw.PreferencesGroup(title="Hardware")
        self.card_row = Adw.ActionRow(title="Wi-Fi card", subtitle="Detecting…")
        self.hardware.add(self.card_row)
        self.usb = Adw.ExpanderRow(
            title="USB Wi-Fi adapters", subtitle="Find adapters that can host while staying connected"
        )
        self.usb_label = Gtk.Label(
            xalign=0, wrap=True, selectable=True, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12
        )
        self.usb_label.add_css_class("monospace")
        usb_buttons = Gtk.Box(spacing=6, margin_top=6, margin_bottom=6, margin_start=12)
        for label, args in (("Scan", ("scan-usb",)), ("Recommend", ("recommend",))):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, a=args: self._run_text(a))
            usb_buttons.append(button)
        usb_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        usb_box.append(usb_buttons)
        usb_box.append(self.usb_label)
        self.usb.add_row(usb_box)
        self.hardware.add(self.usb)
        self.pages["hardware"].add(self.hardware)

    # ── updates ───────────────────────────────────────────────────────────────

    @staticmethod
    def _chosen(row: Adw.ComboRow, choices: Choices) -> str:
        return choices.at(row.get_selected()).value

    def _fill_channels(self) -> None:
        """The channel list depends on the band; keep the choice when it still exists."""
        keep = self._chosen(self.channel, self._channels)
        self._channels = channel_options(self._chosen(self.band, BANDS))
        self.channel_model.splice(0, self.channel_model.get_n_items(), self._channels.labels)
        self.channel.set_selected(self._channels.index(keep))

    def _describe_speed(self) -> None:
        self.speed.set_subtitle(WIDTHS.at(self.speed.get_selected()).about)

    def _describe_security(self) -> None:
        security, method = self._chosen(self.security, SECURITY), self._chosen(self.method, METHODS)
        self.security.set_subtitle(security_note(security, method))

    def _describe_data_cap(self) -> None:
        self.data_cap.set_subtitle(self._cap_choices.at(self.data_cap.get_selected()).about)
        self.total_cap.set_subtitle(self._total_choices.at(self.total_cap.get_selected()).about)
        self.total_action.set_subtitle(TOTAL_CAP_ACTION.at(self.total_action.get_selected()).about)
        total = self._chosen(self.total_cap, self._total_choices) != "off"
        self.total_action.set_visible(total)
        self.cap_period.set_visible(total or self._chosen(self.data_cap, self._cap_choices) != "off")

    def _describe_cap_period(self) -> None:
        self.cap_period.set_subtitle(DATA_CAP_PERIOD.at(self.cap_period.get_selected()).about)

    def _describe_idle_stop(self) -> None:
        self.idle_stop.set_subtitle(self._idle_choices.at(self.idle_stop.get_selected()).about)

    def _describe_metered(self) -> None:
        self.metered.set_subtitle(METERED.at(self.metered.get_selected()).about)

    def _on_method_selected(self, *_: object) -> None:
        self._describe_method()
        self._describe_security()
        self._describe_ipv6()

    def _describe_ipv6(self) -> None:
        self.ipv6_row.set_subtitle(ipv6_note(self._chosen(self.method, METHODS)))

    def _describe_method(self) -> None:
        self.method.set_subtitle(METHODS.at(self.method.get_selected()).about)

    def _sync(self, key: str, current: T, value: T, setter: Callable[[T], object]) -> None:
        """Only overwrite a field the user hasn't changed since the last sync."""
        last = self._synced.get(key)
        if last is None or current == last:
            setter(value)
            self._synced[key] = value

    def _sync_choice(self, key: str, row: Adw.ComboRow, choices: Choices, value: Optional[str]) -> None:
        self._note_offered(key, choices.get(value) is not None)
        self._sync(key, row.get_selected(), choices.index(value), row.set_selected)

    def _note_offered(self, key: str, offered: bool) -> None:
        (self._not_offered.discard if offered else self._not_offered.add)(key)

    def update(self, data: Optional[Status], detect: Optional[Detect]) -> None:
        config = data.get("config") if data else None
        if not data or not config:
            return
        self._updating = True
        try:
            self._sync("ssid", self.ssid.get_text(), config.get("ssid") or "", self.ssid.set_text)
            untouched = self.channel.get_selected() == self._synced.get("channel")
            self._sync_choice("band", self.band, BANDS, config.get("band") or "bg")
            if untouched:
                self._synced.pop("channel", None)  # another band has other channels: show the saved one
            self._sync_choice("channel", self.channel, self._channels, config.get("channel"))
            self._sync_choice("width", self.speed, WIDTHS, config.get("width"))
            self._sync_choice("security", self.security, SECURITY, config.get("security"))
            self._sync_choice("metered", self.metered, METERED, config.get("metered"))
            allowed = ", ".join(config.get("allowed_macs") or [])
            self._sync("allowed_macs", self.allowed.get_text(), allowed, self.allowed.set_text)
            self._sync_choice("method", self.method, METHODS, config.get("method"))

            names = [i["name"] for i in data.get("interfaces") or [] if i.get("type") != "AP"]
            if names != self._ifaces:
                self.iface_model.splice(1, self.iface_model.get_n_items() - 1, names)
                self._ifaces = names
            wanted = config.get("interface")
            self._note_offered("interface", not wanted or wanted in names)
            iface_index = names.index(wanted) + 1 if wanted in names else 0
            self._sync("interface", self.iface.get_selected(), iface_index, self.iface.set_selected)
            self._sync("hidden", self.hidden.get_active(), bool(config.get("hidden")), self.hidden.set_active)
            self._sync("isolate", self.isolate.get_active(), bool(config.get("isolate")), self.isolate.set_active)
            self._sync("ipv6", self.ipv6.get_active(), bool(config.get("ipv6")), self.ipv6.set_active)
            self._sync_idle_stop(config.get("idle_stop"))
            self._sync_data_cap(config.get("data_cap"))
            self._sync_total_cap(config["total_cap"])
            self._sync_choice("total_cap_action", self.total_action, TOTAL_CAP_ACTION, config["total_cap_action"])
            self._sync_choice("data_cap_period", self.cap_period, DATA_CAP_PERIOD, config.get("data_cap_period"))

            hotspot = data.get("hotspot")
            deletable = deletable_profiles(config, hotspot.get("profile") if hotspot else None)
            if deletable != self._deletable:
                self.delete_model.splice(0, self.delete_model.get_n_items(), deletable)
                self._deletable = deletable
                self._disarm_delete()
            self.delete_row.set_visible(bool(deletable))

            autostart = data.get("autostart")
            self._autostart = autostart
            self.autostart_row.set_sensitive(bool(autostart and autostart.get("init") in AUTOSTART_INITS))
            self.autostart.set_active(bool(autostart and autostart.get("enabled")))
            self.no_password.set_active(data["without_asking"])
            self._sync_schedule(data.get("schedule"), bool(autostart and autostart.get("init") == "systemd"))
        finally:
            self._updating = False
        for part in (self.sites, self.device_groups, self.people, self.guest, self.phones, self.vpn):
            part.show(data)
        self._offer_save()

    def _sync_data_cap(self, mb: Optional[int]) -> None:
        value = data_cap_value(mb)
        if value not in self._cap_choices.values:
            self._cap_choices = data_cap_options(mb)
            self.data_cap_model.splice(0, self.data_cap_model.get_n_items(), self._cap_choices.labels)
            self._synced.pop("data_cap", None)  # the positions moved: show the saved one
        self._sync_choice("data_cap", self.data_cap, self._cap_choices, value)

    def _sync_total_cap(self, mb: Optional[int]) -> None:
        value = data_cap_value(mb)
        if value not in self._total_choices.values:
            self._total_choices = total_cap_options(mb)
            self.total_cap_model.splice(0, self.total_cap_model.get_n_items(), self._total_choices.labels)
            self._synced.pop("total_cap", None)  # the positions moved: show the saved one
        self._sync_choice("total_cap", self.total_cap, self._total_choices, value)

    def _sync_idle_stop(self, minutes: Optional[int]) -> None:
        value = idle_stop_value(minutes)
        if self._idle_choices.get(value) is None:  # a time set with the CLI: offer it
            self._idle_choices = idle_stop_options(minutes)
            self.idle_stop_model.splice(0, self.idle_stop_model.get_n_items(), self._idle_choices.labels)
            self._synced.pop("idle_stop", None)  # the positions moved: show the saved one
        self._sync_choice("idle_stop", self.idle_stop, self._idle_choices, value)

    def _sync_schedule(self, schedule: ScheduleJson, systemd: bool) -> None:
        self.schedule.set_sensitive(systemd)
        self.schedule.set_description(
            "Start and stop the hotspot by itself. Applies at once: outside these times a running hotspot "
            "is stopped. A stop time before the start time is on the next day."
            if systemd
            else "Needs systemd, which this system doesn't use."
        )
        self.schedule_row.set_title(schedule_text(schedule))
        self.schedule_remove.set_visible(schedule is not None)
        if schedule is None:
            return  # nothing to show in the fields: keep what they hold
        self._sync("schedule_on", self.schedule_on.get_text(), schedule["on"], self.schedule_on.set_text)
        self._sync("schedule_off", self.schedule_off.get_text(), schedule["off"], self.schedule_off.set_text)
        if self._schedule_days.get(schedule["days"]) is None:  # days set with the CLI: offer them
            self._schedule_days = schedule_day_options(schedule["days"])
            self.schedule_days_model.splice(0, self.schedule_days_model.get_n_items(), self._schedule_days.labels)
            self._synced.pop("schedule_days", None)  # the positions moved: show the saved ones
        self._sync_choice("schedule_days", self.schedule_days, self._schedule_days, schedule["days"])

    def update_hardware(self, detect: Optional[Detect]) -> None:
        for row in self._hw_rows:
            self.hardware.remove(row)
        self._hw_rows = []
        self.guest.update_hardware(detect)
        cap = detect.get("capability") if detect else None
        if not cap:
            self.card_row.set_subtitle("No Wi-Fi card found" if detect else "Could not run detection")
            return
        parts = [cap.get("chipset"), cap.get("driver") and f"driver {cap['driver']}", cap.get("interface")]
        self.card_row.set_subtitle(esc(" · ".join(p for p in parts if p)))
        for title, subtitle, ok in capability_rows(detect):
            row = Adw.ActionRow(title=esc(title), subtitle=esc(subtitle))
            icon = Gtk.Image(icon_name="emblem-ok-symbolic" if ok else "action-unavailable-symbolic")
            icon.add_css_class("success" if ok else "dim-label")
            describe(icon, "Yes" if ok else "No")
            row.add_suffix(icon)
            self.hardware.add(row)
            self._hw_rows.append(row)
        # keep the USB expander last
        self.hardware.remove(self.usb)
        self.hardware.add(self.usb)

    # ── actions ───────────────────────────────────────────────────────────────

    def _on_save(self, name: str) -> None:
        """Save the settings of page ``name``; what is typed on the others stays unsaved."""
        ssid, password = self.ssid.get_text().strip(), self.password.get_text() if name == "network" else ""
        if name == "network" and not ssid:
            self.window.toast("The network name can't be empty.")
            return
        if password and not 8 <= len(password) <= 63:
            self.window.toast("Passwords need 8–63 characters.")
            return
        try:
            allowed = parse_macs(self.allowed.get_text()) if name == "limits" else []
        except ValueError as exc:
            self.window.toast(f"“{exc}” isn't a MAC address. Use the form aa:bb:cc:dd:ee:ff.")
            return
        index = self.iface.get_selected()
        form = NetworkForm(
            ssid=ssid,
            band=self._chosen(self.band, BANDS),
            channel=self._chosen(self.channel, self._channels),
            width=self._chosen(self.speed, WIDTHS),
            security=self._chosen(self.security, SECURITY),
            metered=self._chosen(self.metered, METERED),
            method=self._chosen(self.method, METHODS),
            interface=self._ifaces[index - 1] if 0 < index <= len(self._ifaces) else "",
            hidden=self.hidden.get_active(),
            isolate=self.isolate.get_active(),
            ipv6=self.ipv6.get_active(),
            allowed_macs=allowed,
            idle_stop=self._chosen(self.idle_stop, self._idle_choices),
            data_cap=self._chosen(self.data_cap, self._cap_choices),
            data_cap_period=self._chosen(self.cap_period, DATA_CAP_PERIOD),
            total_cap=self._chosen(self.total_cap, self._total_choices),
            total_cap_action=self._chosen(self.total_action, TOTAL_CAP_ACTION),
        )

        keys = next(part.keys for part in PARTS if part.name == name)
        changes = {key: value for key, value in form.changes().items() if key in keys}

        def saved() -> None:
            self._forget_synced(keys)
            if name == "network":
                self.password.set_text("")
            note = form.unwatched_note(self._autostart) if name == "limits" else None
            if note:
                self.window.toast(note)

        self.window.run_privileged(
            self.save_buttons[name], lambda: self.window.backend.set_config(changes, password), on_success=saved
        )

    def _forget_synced(self, keys: Sequence[str]) -> None:
        """Show the saved values of ``keys`` again; what is typed elsewhere stays."""
        for key in keys:
            self._synced.pop(key, None)

    def _on_set_schedule(self) -> None:
        try:
            window = schedule_window(self.schedule_on.get_text(), self.schedule_off.get_text())
        except ValueError as exc:
            self.window.toast(str(exc))
            return
        days = self._chosen(self.schedule_days, self._schedule_days)
        self.window.run_privileged(
            self.set_schedule,
            lambda: self.window.backend.set_schedule(window, days),
            on_success=lambda: self._forget_synced(SCHEDULE_KEYS),
        )

    def _on_remove_schedule(self) -> None:
        self.window.run_privileged(self.schedule_remove, self.window.backend.remove_schedule)

    def _on_generate_password(self) -> None:
        self.window.run_privileged(self.new_password, self.window.backend.generate_password)

    def _disarm_delete(self) -> None:
        self._delete_armed = None
        self.delete_btn.set_label("Delete")

    def _on_delete_profile(self) -> None:
        index = self.delete_row.get_selected()
        if index >= len(self._deletable):
            return
        name = self._deletable[index]
        if self._delete_armed != name:
            # Deleting can't be undone: ask for a second click.
            self._delete_armed = name
            self.delete_btn.set_label("Confirm Delete")
            return
        self._disarm_delete()
        self.window.run_privileged(self.delete_btn, lambda: self.window.backend.delete_profile(name))

    def _on_create_profile(self) -> None:
        name = self.new_profile.get_text().strip()
        if not name:
            self.window.toast("Enter a name for the new profile.")
            return
        self.window.run_privileged(
            self.create,
            lambda: self.window.backend.create_profile(name),
            on_success=lambda: self.new_profile.set_text(""),
        )

    def _on_autostart(self, switch: Toggle, _pspec: object) -> None:
        if self._updating:
            return
        enabled = switch.get_active()
        self.window.run_privileged(self.autostart, lambda: self.window.backend.set_autostart(enabled))

    def _on_no_password(self, switch: Toggle, _pspec: object) -> None:
        if self._updating:
            return
        on = switch.get_active()
        self.window.run_privileged(self.no_password, lambda: self.window.backend.set_no_password(on))

    def _on_login_start(self, switch: Toggle, _pspec: object) -> None:
        try:
            set_login_start(switch.get_active())
        except OSError as exc:
            self.window.toast(f"Could not change the login setting: {exc.strerror or exc}")

    def _on_tray_hide(self, switch: Toggle, _pspec: object) -> None:
        hide = switch.get_active()
        try:
            save_gui_prefs({**load_gui_prefs(), "tray_hide_when_off": hide})
        except OSError as exc:
            self.window.toast(f"Could not save the tray setting: {exc.strerror or exc}")
        if self.window.tray is not None:
            self.window.tray.set_hide_when_off(hide)

    def _on_news(self, row: Adw.ComboRow, _pspec: object) -> None:
        self.window.news = NEWS.at(row.get_selected()).value
        try:
            save_gui_prefs(with_news(load_gui_prefs(), self.window.news))
        except OSError as exc:
            self.window.toast(f"Could not save the notification setting: {exc.strerror or exc}")

    def _run_text(self, args: Sequence[str]) -> None:
        self.usb_label.set_label("Working…")
        self.window.run_async(
            lambda: self.window.backend.text(*args),
            self.usb_label.set_label,
            lambda exc: f"Could not run twinfi: {exc}",
        )
