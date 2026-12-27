"""People with passwords of their own: adding one, showing its QR code, and taking it away."""

from __future__ import annotations

from typing import Dict, List, Optional

from gi.repository import Adw, Gtk

from twinfi_cli.schema import Status

from ..backend import Result
from ..compat import EntryField, describe, esc
from ..helpers import other_profile_runs, people_devices, people_problem
from ..protocols import Window


class PeoplePage:
    """The groups on the Settings page about people."""

    def __init__(self, window: Window):
        self.window = window
        self.note = Adw.ActionRow(visible=False)
        self.note.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        self.form = Adw.PreferencesGroup(
            title="People",
            description="Give someone a password of their own. Taking it away later disconnects only their devices; "
            "nobody else has to change anything. The hotspot then uses WPA2, not WPA3.",
        )
        self.name = EntryField("Who is it for? Such as Ana, or TV")
        self.add = Gtk.Button(label="Add", valign=Gtk.Align.CENTER, sensitive=False)
        self.add.connect("clicked", lambda *_: self._add())
        self.name.add_suffix(self.add)
        self.name.on_change(self._offer)
        self.name.on_activate(self._add)
        self.form.add(self.note)
        self.form.add(self.name.widget)
        self.list = Adw.PreferencesGroup(visible=False)
        self.groups: List[Adw.PreferencesGroup] = [self.form, self.list]
        self.rows: Dict[str, Adw.ActionRow] = {}
        self.codes: Dict[str, Gtk.Button] = {}
        self.removes: Dict[str, Gtk.Button] = {}
        self._armed: Optional[str] = None  # whom a second click removes

    def show(self, data: Status) -> None:
        locked = other_profile_runs(data)
        problem = people_problem(data)
        self.note.set_visible(problem is not None)
        if problem is not None:
            self.note.set_title(problem.title)
            self.note.set_subtitle(problem.about)
        devices = {} if locked else people_devices(data)
        for gone in [name for name in self.rows if name not in devices]:
            self.list.remove(self.rows.pop(gone))
            del self.codes[gone], self.removes[gone]
            self._armed = None if self._armed == gone else self._armed
        for name, connected in devices.items():
            if name not in self.rows:
                self._add_row(name)
            self.rows[name].set_subtitle(esc(connected))
        self.list.set_visible(bool(devices))
        self.name.widget.set_sensitive(not locked)

    def _add_row(self, name: str) -> None:
        code = Gtk.Button(label="Show", valign=Gtk.Align.CENTER)
        code.connect("clicked", lambda *_: self._show_code(name))
        describe(code, f"Show the password of {name}")
        remove = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        remove.connect("clicked", lambda *_: self._remove(name))
        describe(remove, f"Remove the password of {name}")
        row = Adw.ActionRow(title=esc(name))
        row.add_suffix(code)
        row.add_suffix(remove)
        self.rows[name], self.codes[name], self.removes[name] = row, code, remove
        self.list.add(row)

    def _offer(self) -> None:
        self.add.set_sensitive(bool(self.name.get_text().strip()))

    def _add(self) -> None:
        name = self.name.get_text().strip()
        if not name:
            return
        shown: List[Result] = []

        def work() -> Result:
            result = self.window.backend.add_person(name)
            shown.append(result)
            return result

        def done() -> None:
            self.name.set_text("")
            self._present(name, shown[-1])

        self.window.run_privileged(self.add, work, done)

    def _show_code(self, name: str) -> None:
        shown: List[Result] = []

        def work() -> Result:
            result = self.window.backend.show_person(name)
            shown.append(result)
            return result

        self.window.run_privileged(self.codes[name], work, lambda: self._present(name, shown[-1]))

    def _present(self, name: str, result: Result) -> None:
        join = result.join
        if join is not None:
            self.window.show_join(join, f"For {name}", result.problem)

    def _remove(self, name: str) -> None:
        if self._armed != name:
            # Their devices would need a new password: ask for a second click.
            if self._armed in self.removes:
                self.removes[self._armed].set_label("Remove")
            self._armed = name
            self.removes[name].set_label("Confirm Remove")
            return
        self._armed = None
        self.removes[name].set_label("Remove")
        self.window.run_privileged(self.removes[name], lambda: self.window.backend.remove_person(name))
