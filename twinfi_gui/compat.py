"""Use the newest libadwaita/GTK widgets available, and fall back on older systems.

The GUI targets libadwaita 1.1 + GTK 4.6 (Ubuntu/Pop!_OS 22.04, Linux Mint 21)
up to the latest release. Each helper here picks the modern widget when the
installed library has it, so up-to-date systems get the current look and
behaviour while older ones still work:

| Helper              | Modern widget (libadwaita)           | Fallback                          |
| ------------------- | ------------------------------------ | --------------------------------- |
| ``toolbar``         | ToolbarView (1.4)                    | vertical Gtk.Box                  |
| ``app_layout``      | OverlaySplitView + ViewSwitcherBar + Breakpoint (1.4) | ViewSwitcher in header |
| ``EntryField``      | EntryRow / PasswordEntryRow (1.2)    | ActionRow + Gtk.Entry             |
| ``switch_row``      | SwitchRow (1.4)                      | ActionRow + Gtk.Switch            |
| ``button_row``      | ButtonRow (1.6)                      | ActionRow + Gtk.Button            |
| ``Spinner``         | Adw.Spinner (1.6)                    | Gtk.Spinner                       |
| ``Dialog``          | Adw.Dialog (1.5, adaptive sheet)     | modal Adw.Window                  |
| ``show_about``      | AboutDialog (1.5) / AboutWindow (1.2)| Gtk.AboutDialog                   |

Outside this module the GUI uses only widgets present in libadwaita 1.1;
``tests/unit/test_gui.py`` enforces that.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from .helpers import shortcuts_ui

ADW_VERSION = (Adw.get_major_version(), Adw.get_minor_version())
HAS_ENTRY_ROW = hasattr(Adw, "EntryRow")
HAS_TOOLBAR_VIEW = hasattr(Adw, "ToolbarView")
HAS_BREAKPOINT = hasattr(Adw, "Breakpoint") and hasattr(Adw, "OverlaySplitView")
HAS_SWITCH_ROW = hasattr(Adw, "SwitchRow")
HAS_BUTTON_ROW = hasattr(Adw, "ButtonRow")
HAS_SPINNER = hasattr(Adw, "Spinner")
HAS_FILE_DIALOG = hasattr(Gtk, "FileDialog")  # GTK 4.10
HAS_DIALOG = hasattr(Adw, "Dialog")
HAS_ABOUT_DIALOG = hasattr(Adw, "AboutDialog")
HAS_ABOUT_WINDOW = hasattr(Adw, "AboutWindow")

ICONS_DIR = Path(__file__).resolve().parent / "data" / "icons"
STYLE = Path(__file__).resolve().parent / "data" / "style.css"
NARROW_WIDTH = "max-width: 680sp"
MEDIUM_WIDTH = "max-width: 840sp"  # beside the sidebar there is room for two tiles in a row, not four


def register_bundled_icons(app_id: str) -> None:
    """Make the app icon findable when running from source or a pip install.

    Distribution packages install it into hicolor; this is a harmless fallback there.
    """
    display = Gdk.Display.get_default()
    if display is not None and ICONS_DIR.is_dir():
        Gtk.IconTheme.get_for_display(display).add_search_path(str(ICONS_DIR))
    Gtk.Window.set_default_icon_name(app_id)


def load_styles() -> None:
    """Add the app's stylesheet to libadwaita's."""
    display = Gdk.Display.get_default()
    if display is not None:
        provider = Gtk.CssProvider()
        provider.load_from_path(str(STYLE))
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def ensure_font_dpi() -> None:
    """Give GTK a DPI when the session doesn't provide one.

    libadwaita 1.5 (Ubuntu 24.04) converts ``sp`` sizes with ``gtk-xft-dpi`` and,
    when it is unset (-1, e.g. X11 without a settings daemon), clamps page
    content to its minimum width. 96 is GTK's own default DPI.
    """
    settings = Gtk.Settings.get_default()
    if settings is not None and settings.get_property("gtk-xft-dpi") <= 0:
        settings.set_property("gtk-xft-dpi", 96 * 1024)


def esc(text: object) -> str:
    """Escape user data for row titles/subtitles and toasts, which are Pango markup."""
    return GLib.markup_escape_text(str(text if text is not None else ""))


# ── layout ────────────────────────────────────────────────────────────────────


def toolbar(top: Gtk.Widget, content: Gtk.Widget, bottom: Optional[Gtk.Widget] = None) -> Gtk.Widget:
    """Header + content (+ bottom bar), with ToolbarView's flat/raised styling when available."""
    if HAS_TOOLBAR_VIEW:
        view = Adw.ToolbarView()
        view.add_top_bar(top)
        view.set_content(content)
        if bottom is not None:
            view.add_bottom_bar(bottom)
        return view
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.append(top)
    content.set_vexpand(True)
    box.append(content)
    if bottom is not None:
        box.append(bottom)
    return box


def app_layout(
    window: Adw.ApplicationWindow,
    header: Adw.HeaderBar,
    stack: Adw.ViewStack,
    content: Gtk.Widget,
    wide_rows: Sequence[Gtk.Box] = (),
    tiles: Sequence[Gtk.FlowBox] = (),
) -> Gtk.Widget:
    """The window's content: ``stack``'s pages in a sidebar, or in a bottom bar when it's narrow.

    ``wide_rows`` are boxes laid out as rows, stacked while the window is narrow; ``tiles``
    show four side by side, or two.
    """
    if not HAS_BREAKPOINT:
        header.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.NARROW))
        for box in wide_rows:
            box.set_orientation(Gtk.Orientation.VERTICAL)
        return toolbar(header, content)
    bar = Adw.ViewSwitcherBar(stack=stack)
    title = Adw.WindowTitle()
    header.set_title_widget(title)
    split = Adw.OverlaySplitView(min_sidebar_width=190, max_sidebar_width=220)
    split.set_sidebar(toolbar(Adw.HeaderBar(title_widget=Adw.WindowTitle(title="twinfi")), _sidebar(stack, title)))
    split.set_content(toolbar(header, content, bar))
    breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(NARROW_WIDTH))
    breakpoint.add_setter(bar, "reveal", True)
    breakpoint.add_setter(split, "collapsed", True)
    breakpoint.add_setter(split, "show-sidebar", False)
    breakpoint.add_setter(split, "enable-show-gesture", False)
    for box in wide_rows:
        breakpoint.add_setter(box, "orientation", Gtk.Orientation.VERTICAL)
    medium = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(MEDIUM_WIDTH))
    for flow in tiles:
        flow.set_min_children_per_line(4)
        for each in (medium, breakpoint):
            each.add_setter(flow, "min-children-per-line", 2)
            each.add_setter(flow, "max-children-per-line", 2)
    window.add_breakpoint(medium)
    window.add_breakpoint(breakpoint)  # last: of those that match, the last one applies
    return split


def _sidebar(stack: Adw.ViewStack, title: Adw.WindowTitle) -> Gtk.Widget:
    """A list of ``stack``'s pages that shows the chosen one, and names it in ``title``."""
    sidebar = Gtk.ListBox()
    sidebar.add_css_class("navigation-sidebar")
    sidebar.add_css_class("app-sidebar")
    pages: List[Adw.ViewStackPage] = []
    child = stack.get_first_child()
    while child is not None:
        pages.append(stack.get_page(child))
        child = child.get_next_sibling()
    for page in pages:
        row = Gtk.Box(spacing=12)
        row.append(Gtk.Image(icon_name=page.get_icon_name()))
        row.append(Gtk.Label(label=page.get_title() or "", xalign=0))
        sidebar.append(row)

    def show(*_: object) -> None:
        name = stack.get_visible_child_name()
        for index, page in enumerate(pages):
            if page.get_name() == name:
                sidebar.select_row(sidebar.get_row_at_index(index))
                title.set_title(page.get_title() or "")

    def chosen(_sidebar: Gtk.ListBox, row: Optional[Gtk.ListBoxRow]) -> None:
        if row is not None:
            stack.set_visible_child_name(pages[row.get_index()].get_name() or "")

    show()
    stack.connect("notify::visible-child", show)
    sidebar.connect("row-selected", chosen)
    return sidebar


def show_shortcuts_in(window: Gtk.ApplicationWindow) -> None:
    """Give ``window`` the action win.show-help-overlay, which opens the keyboard shortcuts."""
    shortcuts = Gtk.Builder.new_from_string(shortcuts_ui(), -1).get_object("shortcuts")
    if isinstance(shortcuts, Gtk.ShortcutsWindow):
        window.set_help_overlay(shortcuts)


def describe(widget: Gtk.Widget, text: str) -> None:
    """What a screen reader says for ``widget``: for a picture, or a button with only an icon."""
    widget.update_property([Gtk.AccessibleProperty.LABEL], [text])


# ── rows ──────────────────────────────────────────────────────────────────────


class EntryField:
    """A labelled text entry row with a uniform API across libadwaita versions."""

    widget: Adw.PreferencesRow
    _entry: Union[Adw.EntryRow, Gtk.Entry, Gtk.PasswordEntry]

    def __init__(self, title: str, password: bool = False):
        if HAS_ENTRY_ROW:
            row = Adw.PasswordEntryRow(title=title) if password else Adw.EntryRow(title=title)
            self.widget = self._entry = row
        else:
            fallback = Adw.ActionRow(title=title)
            entry = Gtk.PasswordEntry(show_peek_icon=True) if password else Gtk.Entry()
            entry.set_valign(Gtk.Align.CENTER)
            entry.set_hexpand(True)
            fallback.add_suffix(entry)
            fallback.set_activatable_widget(entry)
            self.widget, self._entry = fallback, entry

    def get_text(self) -> str:
        return self._entry.get_text()

    def set_text(self, text: str) -> None:
        self._entry.set_text(text)

    def add_suffix(self, widget: Gtk.Widget) -> None:
        """Put ``widget`` at the end of the row."""
        row = self.widget
        if isinstance(row, Adw.ActionRow) or (HAS_ENTRY_ROW and isinstance(row, Adw.EntryRow)):
            row.add_suffix(widget)

    def on_activate(self, activated: Callable[[], object]) -> None:
        """Call ``activated`` on Enter."""
        signal = "entry-activated" if HAS_ENTRY_ROW else "activate"
        self._entry.connect(signal, lambda *_: activated())

    def on_change(self, changed: Callable[[], object]) -> None:
        self._entry.connect("changed", lambda *_: changed())


# Quoted: evaluated at import, and libadwaita < 1.4 has no SwitchRow.
Toggle = Union["Adw.SwitchRow", Gtk.Switch]


def switch_row(title: str, subtitle: str = "") -> Tuple[Adw.ActionRow, Toggle]:
    """Returns ``(row, toggle)``; ``toggle`` has ``active`` / ``get_active`` / ``notify::active``."""
    if HAS_SWITCH_ROW:
        modern = Adw.SwitchRow(title=title, subtitle=subtitle)
        return modern, modern
    row = Adw.ActionRow(title=title, subtitle=subtitle)
    switch = Gtk.Switch(valign=Gtk.Align.CENTER)
    row.add_suffix(switch)
    row.set_activatable_widget(switch)
    return row, switch


def button_row(
    title: str, on_activate: Callable[[], object], style: str = "", subtitle: str = ""
) -> Tuple[Adw.PreferencesRow, Gtk.Widget]:
    """A row that performs an action. Returns ``(row, sensitive_target)``."""
    if HAS_BUTTON_ROW:
        modern = Adw.ButtonRow(title=title)
        if style:
            modern.add_css_class(style)
        modern.connect("activated", lambda *_: on_activate())
        return modern, modern
    row = Adw.ActionRow(title=subtitle)
    button = Gtk.Button(label=title, valign=Gtk.Align.CENTER)
    if style:
        button.add_css_class(style)
    button.connect("clicked", lambda *_: on_activate())
    row.add_suffix(button)
    return row, button


# ── feedback ──────────────────────────────────────────────────────────────────


class Spinner:
    """Busy indicator: Adw.Spinner where available, else Gtk.Spinner."""

    widget: Union[Adw.Spinner, Gtk.Spinner]

    def __init__(self) -> None:
        self.widget = Adw.Spinner() if HAS_SPINNER else Gtk.Spinner()
        self.widget.set_visible(False)

    def set_busy(self, busy: bool) -> None:
        self.widget.set_visible(busy)
        if isinstance(self.widget, Gtk.Spinner):
            self.widget.set_spinning(busy)


class Working:
    """Marks ``widget``, whose action runs, until :meth:`end`: a spinner in its row, and it takes no click."""

    def __init__(self, widget: Gtk.Widget) -> None:
        self.widget = widget
        widget.add_css_class("working")
        widget.set_can_target(False)  # not insensitive: the pages decide about that
        self._row = _row_around(widget)
        self._spinner = Spinner()
        if self._row is not None:
            self._row.add_suffix(self._spinner.widget)
            self._spinner.set_busy(True)

    def end(self) -> None:
        self.widget.remove_css_class("working")
        self.widget.set_can_target(True)
        if self._row is not None:
            self._row.remove(self._spinner.widget)


def _row_around(widget: Gtk.Widget) -> Optional[Union[Adw.ActionRow, Adw.EntryRow]]:
    """The row ``widget`` is, or is in, if a spinner can go at its end."""
    each: Optional[Gtk.Widget] = widget
    while each is not None:
        if isinstance(each, Adw.ActionRow) or (HAS_ENTRY_ROW and isinstance(each, Adw.EntryRow)):
            return each
        each = each.get_parent()
    return None


class Dialog:
    """A titled dialog: adaptive Adw.Dialog (bottom sheet on phones) or a modal window."""

    def __init__(self, parent: Gtk.Window, title: str, child: Gtk.Widget, width: int = 360, height: int = -1):
        """As high as ``child``, or ``height`` for one that changes; it scrolls in a lower window."""
        self.parent = parent
        if height > 0:  # without one, Adw.Dialog shows a scrolling child at its least height
            child = Gtk.ScrolledWindow(
                child=child, hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, vexpand=True
            )
        content = toolbar(Adw.HeaderBar(), child)
        self.widget: Union[Adw.Dialog, Adw.Window]
        if HAS_DIALOG:
            dialog = Adw.Dialog(title=title, content_width=width, content_height=height)
            dialog.set_child(content)
            self.widget = dialog
        else:
            window = Adw.Window(transient_for=parent, modal=True, title=title, default_width=width, resizable=False)
            window.set_content(content)
            self.widget = window
        self.closed = False
        self.widget.connect("close-request" if isinstance(self.widget, Adw.Window) else "closed", self._on_closed)

    def _on_closed(self, *_: object) -> bool:
        self.closed = True
        return False

    def present(self) -> None:
        if isinstance(self.widget, Adw.Window):
            self.widget.present()
        else:
            self.widget.present(self.parent)

    def close(self) -> None:
        self.closed = True  # Adw.Dialog says so only once it has slid away
        self.widget.close()


_choosers: List[Gtk.FileChooserNative] = []  # those open: GTK doesn't hold on to them


def ask_where_to_save(parent: Gtk.Window, name: str, chosen: Callable[[Gio.File], object]) -> None:
    """Ask for a file to save to, suggesting ``name``; ``chosen`` isn't called if the user changes their mind."""
    _ask_for_file(parent, chosen, name)


def ask_what_to_open(parent: Gtk.Window, chosen: Callable[[Gio.File], object]) -> None:
    """Ask for a file to read, as ask_where_to_save."""
    _ask_for_file(parent, chosen, None)


def _ask_for_file(parent: Gtk.Window, chosen: Callable[[Gio.File], object], save_as: Optional[str]) -> None:
    title = "Open" if save_as is None else "Save"
    if HAS_FILE_DIALOG:
        dialog = Gtk.FileDialog(title=title)

        def finished(_dialog: Optional[GObject.Object], result: Gio.AsyncResult) -> None:
            try:
                file = dialog.open_finish(result) if save_as is None else dialog.save_finish(result)
            except GLib.Error:  # dismissed
                return
            if file is not None:
                chosen(file)

        if save_as is None:
            dialog.open(parent, None, finished)
        else:
            dialog.set_initial_name(save_as)
            dialog.save(parent, None, finished)
        return
    action = Gtk.FileChooserAction.OPEN if save_as is None else Gtk.FileChooserAction.SAVE
    chooser = Gtk.FileChooserNative(title=title, transient_for=parent, action=action)
    if save_as is not None:
        chooser.set_current_name(save_as)

    def answered(_chooser: Gtk.FileChooserNative, response: int) -> None:
        file = chooser.get_file() if response == Gtk.ResponseType.ACCEPT else None
        chooser.destroy()
        _choosers.remove(chooser)
        if file is not None:
            chosen(file)

    chooser.connect("response", answered)
    _choosers.append(chooser)
    chooser.show()


def copy_to_clipboard(widget: Gtk.Widget, text: str) -> None:
    # PyGObject has no Gdk.Clipboard.set_text (it isn't introspectable); set()
    # wraps the string in a GValue.
    widget.get_clipboard().set(text)


def open_address(parent: Gtk.Window, url: str) -> None:
    """Open ``url`` in the browser."""
    Gtk.show_uri(parent, url, Gdk.CURRENT_TIME)


def show_about(parent: Optional[Gtk.Window], version: str, app_id: str) -> None:
    name, comments = "twinfi", "Run a Wi-Fi hotspot while staying connected to Wi-Fi."
    website, issues = "https://github.com/krotrn/twinfi", "https://github.com/krotrn/twinfi/issues"
    support = "https://www.buymeacoffee.com/krotrn"
    developers, license_type = ["krotrn and contributors"], Gtk.License.MIT_X11
    if HAS_ABOUT_DIALOG:
        dialog = Adw.AboutDialog(
            application_name=name,
            application_icon=app_id,
            version=version,
            comments=comments,
            website=website,
            issue_url=issues,
            developers=developers,
            license_type=license_type,
        )
        dialog.add_link("Support twinfi", support)
        dialog.present(parent)
    elif HAS_ABOUT_WINDOW:
        window = Adw.AboutWindow(
            transient_for=parent,
            application_name=name,
            application_icon=app_id,
            version=version,
            comments=comments,
            website=website,
            issue_url=issues,
            developers=developers,
            license_type=license_type,
        )
        window.add_link("Support twinfi", support)
        window.present()
    else:
        about = Gtk.AboutDialog(
            transient_for=parent,
            modal=True,
            program_name=name,
            logo_icon_name=app_id,
            version=version,
            comments=comments,
            website=website,
            authors=developers,
            license_type=license_type,
        )
        about.add_credit_section("Support twinfi", [f"Buy Me a Coffee {support}"])
        about.present()
