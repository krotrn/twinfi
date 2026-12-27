"""What happens while a VPN is connected, line by line."""

from __future__ import annotations

from gi.repository import GLib, Gtk

from .compat import Dialog, copy_to_clipboard, describe
from .connecting import Connecting


class LogView:
    """The lines of a log, as they come; it follows the newest unless the user scrolled up."""

    def __init__(self) -> None:
        self.text = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=12,
            bottom_margin=12,
            left_margin=12,
            right_margin=12,
        )
        self.text.add_css_class("log")
        describe(self.text, "The log")
        self.widget = Gtk.ScrolledWindow(
            child=self.text, hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=220, vexpand=True
        )
        self.widget.add_css_class("card")
        self._bottom, self._at = True, 0.0
        place = self.widget.get_vadjustment()
        place.connect("value-changed", lambda *_: self._scrolled(place))
        place.connect("changed", lambda *_: self._grown(place))

    def _scrolled(self, place: Gtk.Adjustment) -> None:
        value = place.get_value()
        if value + place.get_page_size() >= place.get_upper() - 24:
            self._bottom = True
        elif value < self._at:  # not only the text that grew
            self._bottom = False
        self._at = value

    def _grown(self, place: Gtk.Adjustment) -> None:
        def to_end() -> bool:
            place.set_value(place.get_upper() - place.get_page_size())
            return False

        if self._bottom:
            GLib.idle_add(to_end)  # not while it is being laid out

    def add(self, line: str) -> None:
        buffer = self.text.get_buffer()
        buffer.insert(buffer.get_end_iter(), ("\n" if buffer.get_char_count() else "") + line)

    def clear(self) -> None:
        self.text.get_buffer().set_text("")

    def said(self) -> str:
        buffer = self.text.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)


class LogDialog:
    """What happens while a VPN is connected. It stays open however that ends."""

    def __init__(self, parent: Gtk.Window, name: str, attempt: Connecting) -> None:
        self.log = LogView()
        attempt.follow(self.log.add)
        body = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            margin_top=12,
            margin_bottom=24,
            margin_start=18,
            margin_end=18,
        )
        body.append(self.log.widget)
        copy = Gtk.Button(label="Copy", halign=Gtk.Align.CENTER)
        copy.add_css_class("pill")
        copy.connect("clicked", lambda *_: copy_to_clipboard(copy, self.log.said()))
        body.append(copy)
        self.dialog = Dialog(parent, f"Connecting {name}", body, width=560, height=420)

    def present(self) -> None:
        self.dialog.present()
