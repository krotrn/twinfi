"""Share dialog: QR code + network name + password."""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from twinfi_cli.schema import Join, PhoneJson
from twinfi_cli.share import wifi_share_string

from .compat import Dialog, copy_to_clipboard, describe
from .helpers import qr_pixels


def qr_texture(payload: str) -> Optional[Gdk.Texture]:
    """A Gdk.Texture of the QR code, or None if the qrcode module is missing."""
    drawn = qr_pixels(payload)
    if drawn is None:
        return None
    side, rgb = drawn
    return Gdk.MemoryTexture.new(side, side, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(rgb), side * 3)


def _body() -> Gtk.Box:
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=12,
        margin_top=12,
        margin_bottom=24,
        margin_start=24,
        margin_end=24,
    )


def _code(texture: Gdk.Texture, about: str) -> Gtk.Widget:
    frame = Gtk.Box(halign=Gtk.Align.CENTER)
    frame.add_css_class("card")
    picture = Gtk.Picture.new_for_paintable(texture)
    picture.set_size_request(240, 240)
    describe(picture, about)
    frame.append(picture)
    return frame


def _to_copy(fields: Sequence[Tuple[str, str]]) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup()
    for title, value in fields:
        row = Adw.ActionRow(title=title)
        label = Gtk.Label(label=value, selectable=True, wrap=True, xalign=1)
        label.add_css_class("monospace")
        row.add_suffix(label)
        button = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Copy")
        button.add_css_class("flat")
        describe(button, f"Copy the {title.lower()}")
        button.connect("clicked", lambda _b, v=value: copy_to_clipboard(group, v))
        row.add_suffix(button)
        group.add(row)
    return group


def join_box(ssid: str, password: str, hidden: bool = False, note: str = "") -> Gtk.Box:
    """How to join: the QR code, the network name and the password, with a ``note`` if there is one."""
    body = _body()
    texture = qr_texture(wifi_share_string(ssid, password, hidden))
    if texture is not None:
        body.append(_code(texture, f"QR code to join {ssid}"))
        hint = Gtk.Label(label="Point a phone camera at the code to join.", wrap=True)
    else:
        hint = Gtk.Label(label="Install python3-qrcode to show a QR code.", wrap=True)
    hint.add_css_class("dim-label")
    body.append(hint)
    if note:
        warning = Gtk.Label(label=note, wrap=True)
        warning.add_css_class("warning")
        body.append(warning)

    body.append(_to_copy([("Network name", ssid), ("Password", password)]))
    return body


class ShareDialog:
    def __init__(self, parent: Gtk.Window, join: Join, title: str, note: str):
        self.dialog = Dialog(parent, title, join_box(join["ssid"], join["password"], join["hidden"], note))

    def present(self) -> None:
        self.dialog.present()


def phone_box(phones: PhoneJson) -> Gtk.Box:
    """How to open the page that controls the hotspot, on a phone that may."""
    body = _body()
    address, password = phones["address"], phones["password"]
    texture = qr_texture(address) if address else None
    if address and texture is not None:
        body.append(_code(texture, f"QR code for {address}"))
    steps = (
        "On the phone, connected to the hotspot, scan the code or type the address. The first time, the browser "
        "warns about the certificate, because this computer made it itself: continue anyway."
        if address
        else "The page has an address once the hotspot runs."
    )
    hint = Gtk.Label(label=steps, wrap=True, justify=Gtk.Justification.CENTER)
    hint.add_css_class("dim-label")
    body.append(hint)
    fields = [("Address", address)] if address else []
    if password is not None:
        fields.append(("Password", password))
    if fields:
        body.append(_to_copy(fields))
    if password is not None:
        once = Gtk.Label(label="Note the password: it isn't shown again.", wrap=True)
        once.add_css_class("warning")
        body.append(once)
    if phones["fingerprint"]:
        proof = Gtk.Label(
            label=f"The certificate's SHA-256 fingerprint:\n{phones['fingerprint']}",
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            justify=Gtk.Justification.CENTER,
        )
        proof.add_css_class("caption")
        proof.add_css_class("dim-label")
        body.append(proof)
    return body


class PhoneDialog:
    def __init__(self, parent: Gtk.Window, phones: PhoneJson):
        self.dialog = Dialog(parent, "Control from a phone", phone_box(phones))

    def present(self) -> None:
        self.dialog.present()
