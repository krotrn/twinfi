"""The icon in the panel: org.kde.StatusNotifierItem, and its registration with the tray."""

from __future__ import annotations

import os
from typing import Callable, Dict, List, Optional, Sequence

from gi.repository import Gio, GLib

from ..helpers import MenuItem
from .bus import PROPERTIES, props_call, register_object
from .menu import INTERFACE as MENU_INTERFACE
from .menu import MENU_PATH, MENU_XML, Menu
from .pixmaps import Pixmap

WATCHERS = ("org.kde.StatusNotifierWatcher", "org.freedesktop.StatusNotifierWatcher")
ITEM_PATH = "/StatusNotifierItem"

ITEM_XML = """<node>{}</node>""".format(
    "".join(
        f"""
  <interface name="{name}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <method name="ProvideXdgActivationToken"><arg type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewMenu"/>
    <signal name="NewStatus"><arg type="s"/></signal>
  </interface>"""
        for name in ("org.kde.StatusNotifierItem", "org.freedesktop.StatusNotifierItem")
    )
)


class TrayIcon:
    """One tray icon. ``on_activate(token)`` runs on a click on the icon (``token``
    is the xdg-activation token for Wayland, or None); ``on_menu(key)`` on a menu
    item (see :class:`.menu.Menu`); ``on_change(available)`` whenever a tray starts or stops showing it.

    With ``use_icon_names`` False, ``IconName`` stays "" and the panel draws the
    pixmaps. ``IconThemePath`` is always "": Quickshell reads it as a flat
    folder of icons, not a theme tree, and then shows a "missing icon" picture
    instead of falling back to the pixmaps or the system theme.
    """

    def __init__(
        self,
        item_id: str,
        title: str,
        on_activate: Callable[[Optional[str]], None],
        on_menu: Callable[[str], None],
        on_change: Optional[Callable[[bool], None]] = None,
        use_icon_names: bool = True,
    ):
        self.item_id, self.title, self.use_icon_names = item_id, title, use_icon_names
        self.on_activate, self.on_menu, self.on_change = on_activate, on_menu, on_change
        self.icon = ""  # the icon shown, whether or not its name is published
        self.icon_name = ""  # the published IconName: "" when the panel can't look it up
        self.pixmaps: List[Pixmap] = []
        self.status = "Active"
        self.tooltip = ("", "")
        self.menu = Menu(on_menu)
        self.available = False
        self._watcher: Optional[str] = None
        self._have_name = False
        self._token: Optional[str] = None
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self.bus: Optional[Gio.DBusConnection]
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            self.bus = None
            return
        self._ids = [
            register_object(self.bus, ITEM_PATH, iface, self._item_call)
            for iface in Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces
        ]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self._ids.append(register_object(self.bus, MENU_PATH, menu, self.menu.call))
        self._owner = Gio.bus_own_name_on_connection(
            self.bus, self.name, Gio.BusNameOwnerFlags.NONE, self._on_name_acquired, None
        )
        self._watches = [
            Gio.bus_watch_name_on_connection(
                self.bus, watcher, Gio.BusNameWatcherFlags.NONE, self._on_watcher_appeared, self._on_watcher_vanished
            )
            for watcher in WATCHERS
        ]

    # ── public ────────────────────────────────────────────────────────────────

    def update(
        self,
        icon: str,
        title: str,
        body: str,
        items: List[MenuItem],
        pixmaps: Sequence[Pixmap] = (),
        status: str = "Active",
    ) -> None:
        """Show a new state; emits only the change signals that apply.

        ``icon`` is the icon's name; it is published only with ``use_icon_names``.
        ``status`` is "Active", or "Passive" to let the panel hide the icon.
        """
        if status != self.status:
            self.status = status
            self._emit_item("NewStatus", GLib.Variant("(s)", (status,)))
        if icon != self.icon:
            self.icon, self.pixmaps = icon, list(pixmaps)
            self.icon_name = icon if self.use_icon_names else ""
            self._emit_item("NewIcon")
        if (title, body) != self.tooltip:
            self.tooltip = (title, body)
            self._emit_item("NewToolTip")
        if self.menu.set_items(items):
            self._emit(MENU_PATH, MENU_INTERFACE, "LayoutUpdated", GLib.Variant("(ui)", (self.menu.revision, 0)))

    def close(self) -> None:
        if self.bus is None:
            return
        for watch in self._watches:
            Gio.bus_unwatch_name(watch)
        Gio.bus_unown_name(self._owner)
        for reg in self._ids:
            self.bus.unregister_object(reg)
        self.bus = None
        self._set_available(False)

    # ── registration with the tray ────────────────────────────────────────────

    def _on_name_acquired(self, *_: object) -> None:
        self._have_name = True
        self._register()

    def _on_watcher_appeared(self, _bus: Gio.DBusConnection, name: str, _owner: str) -> None:
        if self._watcher is None:
            self._watcher = name
            self._register()

    def _on_watcher_vanished(self, _bus: Gio.DBusConnection, name: str) -> None:
        if name == self._watcher:
            self._watcher = None
            self._set_available(False)

    def _register(self) -> None:
        if self.bus is None or not self._have_name or self._watcher is None:
            return
        watcher = self._watcher

        def done(bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
            try:
                bus.call_finish(result)
            except GLib.Error:
                self._set_available(False)
                return
            self._set_available(watcher == self._watcher)

        self.bus.call(
            watcher,
            "/StatusNotifierWatcher",
            watcher,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self.name,)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            done,
        )

    def _set_available(self, available: bool) -> None:
        if available != self.available:
            self.available = available
            if self.on_change:
                self.on_change(available)

    def _emit(self, path: str, iface: str, signal: str, params: Optional[GLib.Variant] = None) -> None:
        if self.bus is not None:
            self.bus.emit_signal(None, path, iface, signal, params)

    def _emit_item(self, signal: str, params: Optional[GLib.Variant] = None) -> None:
        for iface in ("org.kde.StatusNotifierItem", "org.freedesktop.StatusNotifierItem"):
            self._emit(ITEM_PATH, iface, signal, params)

    # ── org.kde.StatusNotifierItem ────────────────────────────────────────────

    def _item_props(self) -> Dict[str, GLib.Variant]:
        v = GLib.Variant
        return {
            "Category": v("s", "Hardware"),
            "Id": v("s", self.item_id),
            "Title": v("s", self.title),
            "Status": v("s", self.status),
            "WindowId": v("i", 0),
            "IconName": v("s", self.icon_name),
            "IconThemePath": v("s", ""),
            "IconPixmap": v("a(iiay)", self.pixmaps),
            "OverlayIconName": v("s", ""),
            "OverlayIconPixmap": v("a(iiay)", []),
            "AttentionIconName": v("s", ""),
            "AttentionIconPixmap": v("a(iiay)", []),
            "AttentionMovieName": v("s", ""),
            "ToolTip": v("(sa(iiay)ss)", (self.icon_name, [], *self.tooltip)),
            "ItemIsMenu": v("b", False),
            "Menu": v("o", MENU_PATH),
        }

    def _item_call(
        self,
        _bus: Gio.DBusConnection,
        _sender: str,
        _path: str,
        iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if iface == PROPERTIES:
            props_call(self._item_props(), method, params, invocation)
            return
        if method in ("Activate", "SecondaryActivate"):
            token, self._token = self._token, None
            GLib.idle_add(lambda: self.on_activate(token) and False)
        elif method == "ProvideXdgActivationToken":
            self._token = params.unpack()[0]
        invocation.return_value(None)
