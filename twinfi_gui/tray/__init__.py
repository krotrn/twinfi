"""System tray icon: a StatusNotifierItem with a com.canonical.dbusmenu menu.

One module per protocol: ``item`` (the icon in the panel), ``menu`` (its
menu), ``bus`` (exporting objects and properties) and ``pixmaps`` (the
icon as pictures). This package is their interface to the app.

StatusNotifierItem is how apps put an icon in the panel on KDE Plasma, Xfce,
Cinnamon, MATE, Budgie, LXQt, Unity, waybar and other Wayland bars, and
GNOME with the AppIndicator extension (on by default in Ubuntu). The usual
library for it, libayatana-appindicator, is built on GTK 3 and can't load next
to GTK 4, so this speaks the two D-Bus interfaces directly with Gio.

Nothing happens on a desktop without a tray (no StatusNotifierWatcher on the
session bus); ``available`` stays False and the app behaves as before. When a
tray appears later (a panel restart, an extension turned on), the icon
registers itself then.
"""

from __future__ import annotations

from .item import TrayIcon
from .pixmaps import Pixmap, svg_pixmaps

__all__ = ["Pixmap", "TrayIcon", "svg_pixmaps"]
