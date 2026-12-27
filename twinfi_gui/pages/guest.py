"""The guest network: its switch, name and password, and the code guests scan."""

from __future__ import annotations

from typing import Callable, List, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.schema import Detect, Status

from ..backend import Result
from ..compat import EntryField, button_row, esc, switch_row
from ..helpers import guest_problem, guest_state, other_profile_runs
from ..protocols import Window


class GuestPage:
    """The group on the Settings page about the guest network."""

    def __init__(self, window: Window):
        self.window = window
        self._detect: Optional[Detect] = None
        self._updating = False
        self._saved: Optional[str] = None  # its name, while there is one
        self.note = Adw.ActionRow(visible=False)
        self.note.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        self.group = Adw.PreferencesGroup(
            title="Guest network",
            description="A second network with a password of its own. Guests reach the internet, but not your "
            "devices, this computer or each other.",
        )
        self.row, self.switch = switch_row("Guest network")
        self.switch.connect("notify::active", lambda *_: self._switched())
        self.name = EntryField("Name")
        self.password = EntryField("New password (empty: keep it, or a random one)", password=True)
        self.save_row, self.save = button_row(
            "Save", lambda: self._turn_on(self.save), "suggested-action", "Change its name or password"
        )
        self.code_row, self.code = button_row(
            "Show Password and QR Code", self._show, subtitle="What guests need to join"
        )
        for row in (self.note, self.row, self.name.widget, self.password.widget, self.save_row, self.code_row):
            self.group.add(row)
        self.name.on_change(self._offer)
        self.password.on_change(self._offer)
        self.groups: List[Adw.PreferencesGroup] = [self.group]

    def update_hardware(self, detect: Optional[Detect]) -> None:
        self._detect = detect

    def show(self, data: Status) -> None:
        problem, ssid = guest_problem(data, self._detect), data["config"].get("guest_ssid")
        locked = other_profile_runs(data)
        self.note.set_visible(problem is not None)
        if problem is not None:
            self.note.set_title(problem.title)
            self.note.set_subtitle(esc(problem.about))
        cap = self._detect["capability"] if self._detect else None
        can = ssid is not None or cap is None or cap.get("guest_network", True)
        self._updating = True
        try:
            self.switch.set_active(ssid is not None and not locked)
            if ssid != self._saved:
                self.name.set_text(ssid or "")
                self._saved = ssid
        finally:
            self._updating = False
        self.row.set_subtitle(esc(guest_state(data)))
        for widget in (self.row, self.name.widget, self.password.widget):
            widget.set_sensitive(can and not locked)
        self.save_row.set_visible(ssid is not None)
        self.code_row.set_visible(ssid is not None and not locked)
        self._offer()

    def _offer(self) -> None:
        name = self.name.get_text().strip()
        changed = bool(self.password.get_text()) or name not in ("", self._saved)
        self.save.set_sensitive(self._saved is not None and changed)

    def _switched(self) -> None:
        if self._updating:
            return
        if self.switch.get_active():
            self._turn_on(self.switch)
        else:
            self.window.run_privileged(self.switch, self.window.backend.turn_off_guest)

    def _turn_on(self, at: Gtk.Widget) -> None:
        name, password = self.name.get_text().strip(), self.password.get_text()

        def done() -> None:
            self.password.set_text("")

        self._run(at, lambda: self.window.backend.turn_on_guest(name, password), done)

    def _show(self) -> None:
        self._run(self.code, self.window.backend.show_guest, lambda: None)

    def _run(self, at: Gtk.Widget, act: Callable[[], Result], done: Callable[[], None]) -> None:
        """Run ``act``, then show what guests join with."""
        shown: List[Result] = []

        def work() -> Result:
            result = act()
            shown.append(result)
            return result

        def present() -> None:
            done()
            join = shown[-1].join
            if join is not None:
                self.window.show_join(join, "For guests", shown[-1].problem)

        self.window.run_privileged(at, work, present)
