"""Adding a VPN from its file: reading it, and asking for what it doesn't say.

The file is read here, as the user, so what is wrong with it is said before a password is asked for. What goes
to root is one text with everything in it (OpenVpn.text), through standard input.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from gi.repository import Adw, Gio, GLib, Gtk

from twinfi_cli.config import vpnfile
from twinfi_cli.config.vpnfile import Login, OpenVpn, VpnFile
from twinfi_cli.core.errors import UsageError

from .backend import Result
from .compat import Dialog, EntryField, esc
from .connecting import Connecting
from .logview import LogView

# Adds the VPN: its name, its text, what is told how it goes, what closes the dialog, and what to do if it fails.
Add = Callable[[str, str, Connecting, Callable[[], object], Callable[[Result], object]], object]


def read(file: Gio.File) -> VpnFile:
    """The VPN in ``file``; UsageError if there is none that can be used."""
    folder = file.get_parent()
    try:
        text = vpnfile.decode(_content(file))
    except OSError as exc:
        raise UsageError(f"The file can't be read: {exc.strerror}") from exc
    if folder is None:
        return vpnfile.read(text)
    return vpnfile.read(text, lambda name: _content(folder.resolve_relative_path(name), link=name.startswith("/")))


def _content(file: Gio.File, link: bool = True) -> bytes:
    if not file.query_exists(None):
        raise FileNotFoundError(0, "there is no such file")
    if file.query_file_type(Gio.FileQueryInfoFlags.NONE, None) != Gio.FileType.REGULAR:
        raise OSError(0, "it isn't a file")
    if not link and file.query_file_type(Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None) != Gio.FileType.REGULAR:
        raise OSError(0, "it is a link to another file")
    try:
        if file.query_info("standard::size", Gio.FileQueryInfoFlags.NONE, None).get_size() > vpnfile.LARGEST:
            raise UsageError("That file is too large to be a VPN's.")
        return bytes(file.load_contents(None)[1])
    except GLib.Error as exc:
        raise OSError(0, exc.message) from exc


def _label(text: str, *styles: str) -> Gtk.Label:
    label = Gtk.Label(label=text, wrap=True, xalign=0)
    for style in styles:
        label.add_css_class(style)
    return label


def _body() -> Gtk.Box:
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=18,
        margin_top=12,
        margin_bottom=24,
        margin_start=18,
        margin_end=18,
    )


class RefusedDialog:
    """Why a file can't be used."""

    def __init__(self, parent: Gtk.Window, exc: UsageError):
        body = _body()
        body.append(_label(exc.message))
        for hint in exc.hints:
            if "sudo " not in hint:
                body.append(_label(hint, "dim-label"))
        self.dialog = Dialog(parent, "Can't add this VPN", body)

    def present(self) -> None:
        self.dialog.present()


class VpnFileDialog:
    """What to call the VPN, and its login if it has one."""

    def __init__(self, parent: Gtk.Window, vpn: VpnFile, name: str, add: Add):
        self.vpn, self._add = vpn, add
        kind = "OpenVPN" if vpn.kind == "openvpn" else "WireGuard"
        group = Adw.PreferencesGroup(description=esc(f"{kind} server: {vpn.server}"))
        self.name = EntryField("Name")
        self.name.set_text(name)
        self.user = self.password = self.passphrase = None
        fields = [self.name]
        if isinstance(vpn, OpenVpn):
            if vpn.asks_login:
                self.user, self.password = EntryField("User name"), EntryField("Password", password=True)
                self.user.set_text(vpn.login.name)
                self.password.set_text(vpn.login.password)
                fields += [self.user, self.password]
            if vpn.locked or vpn.may_be_locked:
                title = "Password of the key" if vpn.locked else "Password of the certificate, if it has one"
                self.passphrase = EntryField(title, password=True)
                self.passphrase.set_text(vpn.login.passphrase)
                fields.append(self.passphrase)
        for field in fields:
            field.on_change(self._typed)
            field.on_activate(self._go)
            group.add(field.widget)
        body = _body()
        body.append(group)
        self.wrong = _label("", "error")
        self.wrong.set_visible(False)
        body.append(self.wrong)
        for note in vpn.notes:
            body.append(_label(note, "dim-label", "caption"))
        self.button = Gtk.Button(label="Add and Connect", halign=Gtk.Align.CENTER)
        for style in ("suggested-action", "pill"):
            self.button.add_css_class(style)
        self.button.connect("clicked", lambda *_: self._go())
        body.append(self.button)
        self.log = LogView()
        self.log_shown = Gtk.Expander(label="Log", child=self.log.widget, visible=False)
        body.append(self.log_shown)
        self.attempt: Optional[Connecting] = None
        self.dialog = Dialog(parent, "Add a VPN", body, width=420)
        self._typed()

    def present(self) -> None:
        self.dialog.present()

    def _signed(self) -> VpnFile:
        def said(field: Optional[EntryField]) -> str:
            return field.get_text().strip("\r\n") if field is not None else ""  # pasted with its line's end

        if not isinstance(self.vpn, OpenVpn):
            return self.vpn
        return self.vpn.with_login(Login(said(self.user).strip(), said(self.password), said(self.passphrase)))

    def _problem(self) -> Optional[str]:
        """What is wrong with what was typed."""
        try:
            self._signed()
            if self.name.get_text().strip():
                vpnfile.valid_name(self.name.get_text().strip())
        except UsageError as exc:
            return " ".join([exc.message, *exc.hints])
        return None

    def _typed(self) -> None:
        problem = self._problem()
        self._say(problem)
        named = bool(self.name.get_text().strip())
        self.button.set_sensitive(named and problem is None and not self._signed().missing())

    def _say(self, wrong: Optional[str]) -> None:
        self.wrong.set_label(wrong or "")
        self.wrong.set_visible(bool(wrong))

    def _go(self) -> None:
        if self.button.get_sensitive():
            self.button.set_sensitive(False)
            self._say(None)
            self.attempt = attempt = Connecting(time.monotonic())
            self.log.clear()
            attempt.follow(self.log.add)
            self.log_shown.set_visible(True)
            self._tick(attempt)
            GLib.timeout_add(500, self._tick, attempt)
            self._add(self.name.get_text().strip(), self._signed().text(), attempt, self.dialog.close, self._failed)

    def _tick(self, attempt: Connecting) -> bool:
        if attempt.over or self.dialog.closed:
            return False
        self.button.set_label(attempt.about(time.monotonic()))
        return True

    def _failed(self, result: Result) -> None:
        self.button.set_label("Add and Connect")
        self._typed()
        self._say(result.message)
