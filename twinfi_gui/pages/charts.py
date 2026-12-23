"""A bar chart of one series on a card, drawn with GTK alone (no cairo or plotting library)."""

from __future__ import annotations

from typing import List, Optional, Sequence

from gi.repository import Gdk, Graphene, Gtk

from ..compat import describe

HEIGHT = 110
# How far each of a bar's top rows is set in: soft corners from plain rectangles (Gsk.RoundedRect
# crashes from Python).
CORNER = (2.0, 1.0)


def _shade(color: Gdk.RGBA, share: float) -> Gdk.RGBA:
    """``color``, but fainter."""
    faint = Gdk.RGBA()  # takes no arguments from Python
    faint.red, faint.green, faint.blue, faint.alpha = color.red, color.green, color.blue, color.alpha * share
    return faint


def _rect(x: float, y: float, width: float, height: float) -> Graphene.Rect:
    return Graphene.Rect().init(x, y, width, height)


class Bars(Gtk.Widget):
    """The bars side by side. The one under the pointer stands out and says what it is."""

    def __init__(self) -> None:
        super().__init__(has_tooltip=True, hexpand=True, accessible_role=Gtk.AccessibleRole.IMG)
        self.set_size_request(-1, HEIGHT)
        self.add_css_class("chart")
        self.values: Sequence[float] = ()
        self.tips: Sequence[str] = ()
        self.summary = ""
        self._pointer: Optional[float] = None  # its x
        self.connect("query-tooltip", self._on_tooltip)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _motion, x, _y: self._point_at(x))
        motion.connect("leave", lambda *_: self._point_at(None))
        self.add_controller(motion)

    def show_bars(self, values: Sequence[float], tips: Sequence[str], summary: str) -> None:
        """``tips`` say what each bar is; "" where there is nothing to say. ``summary`` is the graph in
        words, for those who can't see it."""
        self.values, self.tips = values, tips
        if summary != self.summary:
            self.summary = summary
            describe(self, summary)
        self.queue_draw()
        self.trigger_tooltip_query()

    def bar_at(self, x: float) -> Optional[int]:
        """The bar whose place, over the full height, ``x`` is in."""
        if self.get_width() <= 0:
            return None
        bar = int(x * len(self.values) / self.get_width())
        return bar if 0 <= bar < len(self.values) else None

    def _point_at(self, x: Optional[float]) -> None:
        self._pointer = x
        self.queue_draw()

    def _on_tooltip(self, _bars: Gtk.Widget, x: int, _y: int, keyboard: bool, tooltip: Gtk.Tooltip) -> bool:
        bar = None if keyboard else self.bar_at(x)
        if bar is None or not self.tips[bar]:
            return False
        tooltip.set_text(self.tips[bar])
        return True

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        color = self.get_style_context().get_color()  # set by the stylesheet
        faint = _shade(color, 0.45)
        snapshot.append_color(_shade(color, 0.25), _rect(0, height - 1, width, 1))
        top = max(self.values, default=0)
        if top <= 0:
            return
        pointed = self.bar_at(self._pointer) if self._pointer is not None else None
        place = width / len(self.values)
        gap = 2.0 if place >= 5 else 1.0
        for i, value in enumerate(self.values):
            if value <= 0:
                continue
            tall, wide = max(round(value / top * height), 2), max(place - gap, 1.0)
            x, y = i * place + gap / 2, height - tall
            shade = color if pointed in (None, i) else faint
            for inset in CORNER if wide > 2 * CORNER[0] and tall > len(CORNER) else ():
                snapshot.append_color(shade, _rect(x + inset, y, wide - 2 * inset, 1))
                y, tall = y + 1, tall - 1
            snapshot.append_color(shade, _rect(x, y, wide, tall))


class ChartCard:
    """``Bars`` with what they show above, the top of the scale, and what the ends of the axis are."""

    def __init__(self) -> None:
        self.title = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.title.add_css_class("heading")
        self.top = Gtk.Label(xalign=1, valign=Gtk.Align.END)
        self.start, self.end = Gtk.Label(xalign=0, hexpand=True), Gtk.Label(xalign=1)
        for label in (self.top, self.start, self.end):
            label.add_css_class("caption")
            label.add_css_class("dim-label")
        for label in (self.title, self.top):
            label.add_css_class("numeric")
        self.bars = Bars()
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.widget.add_css_class("card")
        self.widget.add_css_class("stat-tile")
        rows: List[Gtk.Widget] = [self._row(self.title, self.top), self.bars, self._row(self.start, self.end)]
        for row in rows:
            self.widget.append(row)

    @staticmethod
    def _row(left: Gtk.Widget, right: Gtk.Widget) -> Gtk.Box:
        row = Gtk.Box(spacing=12)
        row.append(left)
        row.append(right)
        return row
