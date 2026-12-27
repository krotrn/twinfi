"""The bar over the pages once twinfi was updated while the app runs."""

from __future__ import annotations

from typing import Callable

from gi.repository import Gtk, Pango


class UpdateNotice:
    """libadwaita has such a bar since 1.3, too new for the oldest the app supports."""

    def __init__(self, restart: Callable[[], object]) -> None:
        self.text = Gtk.Label(xalign=0, hexpand=True, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.button = Gtk.Button(label="Restart", valign=Gtk.Align.CENTER)
        self.button.add_css_class("suggested-action")
        self.button.connect("clicked", lambda *_: restart())
        bar = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8, margin_start=16, margin_end=16)
        bar.append(self.text)
        bar.append(self.button)
        self.widget = Gtk.Revealer(child=bar, reveal_child=False)

    def show(self, version: str, can_restart: bool, waiting: bool) -> None:
        """``waiting``: for what still runs."""
        if not can_restart:
            text = f"twinfi {version} is installed. Quit this app and open it again to use it."
        elif waiting:
            text = "Restarting when what is running has finished…"
        else:
            text = f"twinfi {version} is installed. Restart the app to use it; the hotspot stays on."
        self.text.set_text(text)
        self.button.set_visible(can_restart)
        self.button.set_sensitive(not waiting)
        self.widget.set_reveal_child(True)
