"""The tray icon's menu: com.canonical.dbusmenu, served from a list of :class:`MenuItem`."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from gi.repository import Gio, GLib

from ..helpers import MenuItem
from .bus import INVALID_ARGS, PROPERTIES, Reply, props_call

MENU_PATH = "/MenuBar"
INTERFACE = "com.canonical.dbusmenu"

MENU_XML = """<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
  </interface>
</node>"""

# id -> (item, child ids); id 0 is the root, which has no item.
Nodes = Dict[int, Tuple[Optional[MenuItem], List[int]]]


def number(items: List[MenuItem]) -> Nodes:
    """Give every item an id, depth first from 1."""
    nodes: Nodes = {0: (None, [])}

    def add(item: MenuItem, parent: int) -> None:
        item_id = len(nodes)
        nodes[item_id] = (item, [])
        nodes[parent][1].append(item_id)
        for child in item.children:
            add(child, item_id)

    for item in items:
        add(item, 0)
    return nodes


class Menu:
    """The menu's items and their ids. ``on_click(key)`` runs, from the main loop,
    when a leaf item is clicked."""

    def __init__(self, on_click: Callable[[str], None]) -> None:
        self.on_click = on_click
        self.items: List[MenuItem] = []
        self.nodes: Nodes = {0: (None, [])}
        self.revision = 1

    def set_items(self, items: List[MenuItem]) -> bool:
        """Show ``items``; True when that changed the layout (emit LayoutUpdated then)."""
        if items == self.items:
            return False
        self.items = list(items)
        self.nodes = number(self.items)
        self.revision += 1
        return True

    def known(self, item_id: int) -> bool:
        return item_id in self.nodes

    def item_props(self, item_id: int) -> Dict[str, GLib.Variant]:
        v = GLib.Variant
        item, children = self.nodes[item_id]
        if item is None:
            return {"children-display": v("s", "submenu")}
        if item.key == "-":
            return {"type": v("s", "separator"), "visible": v("b", item.visible)}
        props = {
            # dbusmenu labels use "_" for mnemonics; network names may contain one.
            "label": v("s", item.label.replace("_", "__")),
            "enabled": v("b", item.enabled),
            "visible": v("b", item.visible),
        }
        if children:
            props["children-display"] = v("s", "submenu")
        if item.toggle:
            props["toggle-type"] = v("s", item.toggle)
            props["toggle-state"] = v("i", int(item.checked))
        return props

    def layout(self, item_id: int) -> Tuple[int, Dict[str, GLib.Variant], List[GLib.Variant]]:
        """``(ia{sv}av)`` for an item and everything below it."""
        children = [GLib.Variant("(ia{sv}av)", self.layout(child)) for child in self.nodes[item_id][1]]
        return item_id, self.item_props(item_id), children

    def clicked(self, item_id: int) -> None:
        item, children = self.nodes.get(item_id, (None, []))
        if item is not None and not children:
            key = item.key
            GLib.idle_add(lambda: self.on_click(key) and False)

    # ── D-Bus ─────────────────────────────────────────────────────────────────

    def call(
        self,
        _bus: Gio.DBusConnection,
        _sender: str,
        _path: str,
        iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        """A method call on the menu's object, as :func:`.bus.register_object` passes it."""
        self.handle(iface, method, params, invocation)

    def handle(self, iface: str, method: str, params: GLib.Variant, invocation: Reply) -> None:
        if iface == PROPERTIES:
            props_call(_properties(), method, params, invocation)
            return
        handler = _METHODS.get(method)
        if handler is None:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)
        else:
            handler(self, params, invocation)

    def _get_layout(self, params: GLib.Variant, invocation: Reply) -> None:
        parent = params.unpack()[0]
        if not self.known(parent):
            invocation.return_dbus_error(INVALID_ARGS, f"No item {parent}")
            return
        invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, self.layout(parent))))

    def _get_group_properties(self, params: GLib.Variant, invocation: Reply) -> None:
        ids = [i for i in params.unpack()[0] if self.known(i)]
        invocation.return_value(GLib.Variant("(a(ia{sv}))", ([(i, self.item_props(i)) for i in ids],)))

    def _get_property(self, params: GLib.Variant, invocation: Reply) -> None:
        item_id, name = params.unpack()
        props = self.item_props(item_id) if self.known(item_id) else {}
        if name in props:
            invocation.return_value(GLib.Variant("(v)", (props[name],)))
        else:
            invocation.return_dbus_error(INVALID_ARGS, f"No property {name}")

    def _event(self, params: GLib.Variant, invocation: Reply) -> None:
        item_id, event = params.unpack()[:2]
        if event == "clicked":
            self.clicked(item_id)
        invocation.return_value(None)

    def _event_group(self, params: GLib.Variant, invocation: Reply) -> None:
        errors = []
        for item_id, event, _data, _time in params.unpack()[0]:
            if not self.known(item_id):
                errors.append(item_id)
            elif event == "clicked":
                self.clicked(item_id)
        invocation.return_value(GLib.Variant("(ai)", (errors,)))

    def _about_to_show(self, _params: GLib.Variant, invocation: Reply) -> None:
        invocation.return_value(GLib.Variant("(b)", (False,)))

    def _about_to_show_group(self, _params: GLib.Variant, invocation: Reply) -> None:
        invocation.return_value(GLib.Variant("(aiai)", ([], [])))


def _properties() -> Dict[str, GLib.Variant]:
    return {
        "Version": GLib.Variant("u", 3),
        "TextDirection": GLib.Variant("s", "ltr"),
        "Status": GLib.Variant("s", "normal"),
        "IconThemePath": GLib.Variant("as", []),
    }


# (An annotation, not a type alias: those are evaluated at import.)
_METHODS: Dict[str, Callable[[Menu, GLib.Variant, Reply], None]] = {
    "GetLayout": Menu._get_layout,
    "GetGroupProperties": Menu._get_group_properties,
    "GetProperty": Menu._get_property,
    "Event": Menu._event,
    "EventGroup": Menu._event_group,
    "AboutToShow": Menu._about_to_show,
    "AboutToShowGroup": Menu._about_to_show_group,
}
