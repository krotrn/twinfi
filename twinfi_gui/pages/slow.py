"""Why the hotspot is slow: what twinfi found, each with what to do about it."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.schema import Finding, SlowJson, SpeedJson

from ..compat import Spinner, describe, esc
from ..helpers import finding_button, finding_icon, speed_lines
from ..protocols import Window
from .widgets import back_button, back_on_keys

LOOKING = "Checking the signal, the channel and the limits…"
MEASURING = "Measuring the speed. This takes up to half a minute…"
SPEED_ABOUT = (
    "Downloads up to 50 MB (10 MB on a metered connection) from speed.cloudflare.com, then sends up to 20 MB "
    "to each of up to 5 devices, which counts as data they used. Devices close to a data cap are left out."
)
NOTHING = "Nothing in the hotspot slows it down, as far as twinfi can see"
NOTHING_ABOUT = "If it is slow on this computer too, it's the internet connection itself."


class SlowPage:
    """Shown in the Hotspot tab in place of the hotspot, from :meth:`open` until ``closed`` is called."""

    def __init__(self, window: Window, closed: Callable[[], object]):
        self.window = window
        self.rows: List[Adw.ActionRow] = []
        self.buttons: Dict[str, Gtk.Button] = {}  # by cause: the last one's
        self.measuring = False
        self._asked = 0  # answers to an earlier question are too late
        self.widget = Adw.PreferencesPage()
        back = back_button("Hotspot", closed)
        back.set_hexpand(True)
        self.again = Gtk.Button(label="Check Again", valign=Gtk.Align.START)
        self.again.connect("clicked", lambda *_: self.open())
        self.spinner = Spinner()
        top = Gtk.Box(spacing=12)
        for part in (back, self.spinner.widget, self.again):
            top.append(part)
        header = Adw.PreferencesGroup()
        header.add(top)
        self.widget.add(header)
        self.group = Adw.PreferencesGroup(title="Why is it slow?")
        self.widget.add(self.group)
        self._build_speed()
        back_on_keys(self.widget, closed)

    def _build_speed(self) -> None:
        self.speed = Adw.PreferencesGroup(title="Speed", description=SPEED_ABOUT)
        self.measure = Gtk.Button(label="Measure", valign=Gtk.Align.CENTER)
        self.measure.connect("clicked", lambda *_: self.open(speed=True))
        measure_row = Adw.ActionRow(title="Internet or hotspot: which is the slow part?")
        measure_row.add_suffix(self.measure)
        self.speed.add(measure_row)
        self.speed_rows: List[Adw.ActionRow] = []
        self.widget.add(self.speed)

    def _show_speed(self, speed: Optional[SpeedJson]) -> None:
        for row in self.speed_rows:
            self.speed.remove(row)
        lines = speed_lines(speed, self.window.data) if speed else []
        self.speed_rows = [Adw.ActionRow(title=esc(title), subtitle=esc(text)) for title, text in lines]
        for row in self.speed_rows:
            self.speed.add(row)

    def open(self, speed: bool = False) -> None:
        if self.measuring:
            return  # left and opened again: its answer is still to come
        self.measuring = speed
        self._asked += 1
        asked = self._asked
        self._show([])
        self._show_speed(None)
        self.group.set_description(MEASURING if speed else LOOKING)
        self._set_busy(True)

        def done(answer: Optional[SlowJson]) -> None:
            if asked == self._asked:
                self._answered(answer)

        self.window.run_async(lambda: self.window.backend.why_slow(speed), done, lambda _exc: None)

    def _set_busy(self, busy: bool) -> None:
        self.spinner.set_busy(busy)
        self.again.set_sensitive(not busy)
        self.measure.set_sensitive(not busy)

    def _answered(self, answer: Optional[SlowJson]) -> None:
        self.measuring = False
        self._set_busy(False)
        if answer is None:
            self.group.set_description("Could not check. See /var/log/twinfi.log.")
            return
        self._show(answer["findings"])
        self._show_speed(answer["speed"])
        if not answer["findings"]:
            self.group.set_description("")
            self._add(Adw.ActionRow(title=esc(NOTHING), subtitle=esc(NOTHING_ABOUT)), "emblem-ok-symbolic")
        else:
            self.group.set_description("The first ones matter most.")

    def _show(self, findings: List[Finding]) -> None:
        for row in self.rows:
            self.group.remove(row)
        self.rows, self.buttons = [], {}
        for finding in findings:
            row = Adw.ActionRow(title=esc(finding["title"]), subtitle=esc(f"{finding['detail']}\n{finding['fix']}"))
            self._add(row, finding_icon(finding))
            label = finding_button(finding)
            if label:
                button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                describe(button, f"{label}: {finding['title']}")
                button.connect("clicked", lambda button, chosen=finding: self._act(button, chosen))
                row.add_suffix(button)
                self.buttons[finding["cause"]] = button

    def _add(self, row: Adw.ActionRow, icon: str) -> None:
        row.add_prefix(Gtk.Image(icon_name=icon))
        self.group.add(row)
        self.rows.append(row)

    def _act(self, at: Gtk.Widget, finding: Finding) -> None:
        if finding["settings"]:
            settings = dict(finding["settings"])
            self.window.run_privileged(at, lambda: self.window.backend.set_config(settings))
        elif finding["device"]:
            self.window.show_device(finding["device"])
