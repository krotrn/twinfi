"""Pieces more than one page is built from."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Sequence

from gi.repository import Adw, Gdk, Gtk, Pango

from ..compat import describe
from ..helpers import Badge, CapUsage, Choices, StatTile


def clear(box: Gtk.Box) -> None:
    """Take every widget out of ``box``."""
    child = box.get_first_child()
    while child is not None:
        box.remove(child)
        child = box.get_first_child()


def back_button(label: str, back: Callable[[], object]) -> Gtk.Button:
    """At the top of a page that was opened from a list: ``label`` names the list."""
    content = Gtk.Box(spacing=6)
    content.append(Gtk.Image(icon_name="go-previous-symbolic"))
    content.append(Gtk.Label(label=label))
    button = Gtk.Button(child=content, halign=Gtk.Align.START, margin_bottom=12)
    button.set_tooltip_text(f"Back to {label}")
    describe(button, f"Back to {label}")
    button.add_css_class("flat")
    button.connect("clicked", lambda *_: back())
    return button


def back_on_keys(page: Gtk.Widget, back: Callable[[], object]) -> None:
    """Escape and Alt+Left on ``page`` go back too."""

    def pressed(_keys: Gtk.EventControllerKey, key: int, _code: int, state: Gdk.ModifierType) -> bool:
        wanted = key == Gdk.KEY_Escape or (key == Gdk.KEY_Left and bool(state & Gdk.ModifierType.ALT_MASK))
        if wanted:
            back()
        return wanted

    keys = Gtk.EventControllerKey()
    keys.connect("key-pressed", pressed)
    page.add_controller(keys)


class Tiles:
    """Numbers at a glance, each on a card of its own."""

    def __init__(self) -> None:
        self.widget = Gtk.FlowBox(
            homogeneous=True,
            min_children_per_line=2,
            max_children_per_line=4,
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=12,
            row_spacing=12,
        )
        self.widget.add_css_class("stat-tiles")
        self.values: Dict[str, Gtk.Label] = {}

    def show(self, tiles: Sequence[StatTile]) -> None:
        for tile in tiles:
            if tile.label not in self.values:
                self._add(tile.label)
            self.values[tile.label].set_label(tile.value)

    def _add(self, label: str) -> None:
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
        self.widget.append(Gtk.FlowBoxChild(child=tile, focusable=False))
        self.values[label] = value


class CapCard:
    """How much of a data cap is used, as a bar and in words."""

    def __init__(self) -> None:
        self.bar = Gtk.ProgressBar()
        self.bar.add_css_class("cap-bar")
        self.used = Gtk.Label(xalign=0, wrap=True)
        self.used.add_css_class("numeric")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("card")
        box.add_css_class("stat-tile")
        box.append(self.used)
        box.append(self.bar)
        self.group = Adw.PreferencesGroup(title="Data cap")
        self.group.add(box)

    def show(self, usage: Optional[CapUsage], full: bool) -> None:
        """``usage`` None: hidden. ``full``: devices are slowed for it."""
        self.group.set_visible(usage is not None)
        if usage is None:
            return
        self.used.set_label(usage.text)
        self.bar.set_fraction(usage.fraction)
        describe(self.bar, usage.text)
        (self.bar.add_css_class if full else self.bar.remove_css_class)("full")


class Badges:
    """Short states next to each other; hidden without any."""

    def __init__(self) -> None:
        self.widget = Gtk.Box(spacing=6, visible=False)
        self.shown: List[Badge] = []

    def show(self, badges: List[Badge]) -> None:
        self.widget.set_visible(bool(badges))
        if badges == self.shown:
            return
        self.shown = badges
        clear(self.widget)
        for badge in badges:
            label = Gtk.Label(label=badge.text, ellipsize=Pango.EllipsizeMode.END)
            for style in ("badge", badge.style):
                if style:
                    label.add_css_class(style)
            self.widget.append(label)


class ChoiceSetting:
    """A list to choose from with an Apply button, offered only for a choice that isn't saved."""

    def __init__(self, choices: Choices, clicked: Callable[[], object]):
        self.choices = choices
        self._model = Gtk.StringList.new(choices.labels)
        self.field = Gtk.DropDown(model=self._model, valign=Gtk.Align.CENTER)
        self.button = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER, sensitive=False)
        self.button.connect("clicked", lambda *_: clicked())
        self.setting = Setting(self.button, self.chosen, self.choose)
        self.field.connect("notify::selected", lambda *_: self.setting.offer())

    def chosen(self) -> str:
        return self.choices.at(self.field.get_selected()).value

    def choose(self, value: str) -> None:
        self.field.set_selected(self.choices.index(value))

    def show(self, choices: Choices, saved: str, start: bool) -> None:
        """Offer ``choices``, keeping the one chosen, of which ``saved`` is saved (see Setting.show)."""
        if choices.labels != self.choices.labels:
            chosen, edited = self.chosen(), self.setting.changed()
            self.choices = choices
            self._model.splice(0, self._model.get_n_items(), choices.labels)
            self.choose(chosen)
            start = start or not edited  # the one chosen may not be among them any more
        self.setting.show(saved, start)


class Setting:
    """A field with a button of its own, offered only while the field differs from what is saved."""

    def __init__(self, button: Gtk.Button, read: Callable[[], str], write: Callable[[str], object]):
        self.button, self.read, self._write = button, read, write
        self._saved = ""

    def show(self, saved: str, start: bool = False) -> None:
        """What is saved now. An edit under way stays, unless ``start``: the field is for something else."""
        write = start or (saved != self._saved and not self.changed())  # else the cursor stays where it is
        self._saved = saved
        if write:
            self._write(saved)
        self.offer()

    @property
    def saved(self) -> str:
        return self._saved

    def changed(self) -> bool:
        return self.read() != self._saved

    def offer(self) -> None:
        self.button.set_sensitive(self.changed())
