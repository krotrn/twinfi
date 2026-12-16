"""Exporting D-Bus objects with Gio, and answering their read-only properties."""

from __future__ import annotations

from typing import Callable, Dict, Optional, Protocol

from gi.repository import Gio, GLib

PROPERTIES = "org.freedesktop.DBus.Properties"
INVALID_ARGS = "org.freedesktop.DBus.Error.InvalidArgs"


class Reply(Protocol):
    """How a method call is answered: what handlers need of a ``Gio.DBusMethodInvocation``."""

    # Positional-only: Gio names these parameters differently from test doubles.
    def return_value(self, value: Optional[GLib.Variant], /) -> None:
        """Answer with ``value``."""

    def return_dbus_error(self, name: str, message: str, /) -> None:
        """Answer with the D-Bus error ``name``."""


# Quoted: evaluated at import, and the unit tests stand in a minimal fake for Gio.
MethodCall = Callable[["Gio.DBusConnection", str, str, str, str, "GLib.Variant", "Gio.DBusMethodInvocation"], None]


def register_object(bus: Gio.DBusConnection, path: str, iface: Gio.DBusInterfaceInfo, method_call: MethodCall) -> int:
    """Export ``iface`` at ``path``; Properties calls also go to ``method_call``.

    GLib 2.84 added register_object_with_closures2 and PyGObject now deprecates
    the older closure form, which is all GLib < 2.84 has.
    """
    register = getattr(bus, "register_object_with_closures2", None) or bus.register_object
    reg_id: int = register(path, iface, method_call, None, None)
    return reg_id


def props_call(props: Dict[str, GLib.Variant], method: str, params: GLib.Variant, invocation: Reply) -> None:
    """Answer org.freedesktop.DBus.Properties calls from a dict of variants."""
    if method == "Get":
        name = params.unpack()[1]
        if name in props:
            invocation.return_value(GLib.Variant("(v)", (props[name],)))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownProperty", name)
    elif method == "GetAll":
        invocation.return_value(GLib.Variant("(a{sv})", (props,)))
    else:
        invocation.return_dbus_error("org.freedesktop.DBus.Error.PropertyReadOnly", "Properties are read-only")
