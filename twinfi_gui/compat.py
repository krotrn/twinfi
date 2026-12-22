"""Use the newest libadwaita/GTK widgets available, and fall back on older systems.

The GUI targets libadwaita 1.1 + GTK 4.6 (Ubuntu/Pop!_OS 22.04, Linux Mint 21)
up to the latest release. Each helper here picks the modern widget when the
installed library has it, so up-to-date systems get the current look and
behaviour while older ones still work:

| Helper              | Modern widget (libadwaita)           | Fallback                          |
| ------------------- | ------------------------------------ | --------------------------------- |
| ``toolbar``         | ToolbarView (1.4)                    | vertical Gtk.Box                  |
| ``adaptive_tabs``   | ViewSwitcher + ViewSwitcherBar + Breakpoint (1.4) | narrow ViewSwitcher in header |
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
from typing import Callable, Optional, Tuple, Union

from gi.repository import Adw, Gdk, GLib, Gtk

ADW_VERSION = (Adw.get_major_version(), Adw.get_minor_version())
HAS_ENTRY_ROW = hasattr(Adw, "EntryRow")
HAS_TOOLBAR_VIEW = hasattr(Adw, "ToolbarView")
HAS_BREAKPOINT = hasattr(Adw, "Breakpoint") and hasattr(Adw, "ViewSwitcherBar")
HAS_SWITCH_ROW = hasattr(Adw, "SwitchRow")
HAS_BUTTON_ROW = hasattr(Adw, "ButtonRow")
HAS_SPINNER = hasattr(Adw, "Spinner")
HAS_DIALOG = hasattr(Adw, "Dialog")
HAS_ABOUT_DIALOG = hasattr(Adw, "AboutDialog")
HAS_ABOUT_WINDOW = hasattr(Adw, "AboutWindow")

ICONS_DIR = Path(__file__).resolve().parent / "data" / "icons"
NARROW_WIDTH = "max-width: 550sp"


def register_bundled_icons(app_id: str) -> None:
    """Make the app icon findable when running from source or a pip install.

    Distribution packages install it into hicolor; this is a harmless fallback there.
    """
    display = Gdk.Display.get_default()
    if display is not None and ICONS_DIR.is_dir():
        Gtk.IconTheme.get_for_display(display).add_search_path(str(ICONS_DIR))
    Gtk.Window.set_default_icon_name(app_id)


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


def adaptive_tabs(window: Adw.ApplicationWindow, header: Adw.HeaderBar, stack: Adw.ViewStack) -> Optional[Gtk.Widget]:
    """Tabs in the header on wide windows and in a bottom bar on narrow ones.

    Returns the bottom bar widget (or None) for ``toolbar``.
    """
    if not HAS_BREAKPOINT:
        header.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.NARROW))
        return None
    header.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE))
    bar = Adw.ViewSwitcherBar(stack=stack)
    breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(NARROW_WIDTH))
    breakpoint.add_setter(bar, "reveal", True)
    breakpoint.add_setter(header, "show-title", False)
    window.add_breakpoint(breakpoint)
    return bar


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


class Dialog:
    """A titled dialog: adaptive Adw.Dialog (bottom sheet on phones) or a modal window."""

    def __init__(self, parent: Gtk.Window, title: str, child: Gtk.Widget, width: int = 360):
        self.parent = parent
        content = toolbar(Adw.HeaderBar(), child)
        self.widget: Union[Adw.Dialog, Adw.Window]
        if HAS_DIALOG:
            dialog = Adw.Dialog(title=title, content_width=width)
            dialog.set_child(content)
            self.widget = dialog
        else:
            window = Adw.Window(transient_for=parent, modal=True, title=title, default_width=width, resizable=False)
            window.set_content(content)
            self.widget = window

    def present(self) -> None:
        if isinstance(self.widget, Adw.Window):
            self.widget.present()
        else:
            self.widget.present(self.parent)


def copy_to_clipboard(widget: Gtk.Widget, text: str) -> None:
    # PyGObject has no Gdk.Clipboard.set_text (it isn't introspectable); set()
    # wraps the string in a GValue.
    widget.get_clipboard().set(text)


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
