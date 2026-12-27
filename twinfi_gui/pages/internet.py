"""Taking the internet of a device, or of a group of them: now, for the day once used up, or at set times."""

from __future__ import annotations

from typing import Callable, NamedTuple, Optional, Protocol

from gi.repository import Adw, Gtk

from ..backend import Result, TwinfiBackend
from ..compat import EntryField, esc
from ..helpers import downtime_day_options, downtime_times, screen_time_options, screen_time_value
from ..protocols import Window
from .widgets import ChoiceSetting, Setting

Action = Callable[[TwinfiBackend, str], Result]  # on a device, by its MAC, or a group, by its name


class Act(Protocol):
    """Runs an action, and ``undo`` if asked to, for the device or group shown now, whichever is by then."""

    def __call__(
        self, at: Gtk.Widget, call: Action, done: Optional[Callable[[], object]] = None, undo: Optional[Action] = None
    ) -> None: ...


class Calls(NamedTuple):
    """The backend's methods for a device or a group."""

    pause: Action
    resume: Action
    screen_time: Callable[[TwinfiBackend, str, str], Result]
    downtime: Callable[[TwinfiBackend, str, str, str], Result]


class Shown(NamedTuple):
    """What holds for the device or group, and in words."""

    paused: bool
    pause_text: str
    screen_time: Optional[int]  # minutes a day, of its own
    screen_text: str
    downtime: Optional[str]  # "21:00-07:00 daily", of its own
    downtime_text: str


class InternetSettings:
    def __init__(self, window: Window, act: Act, calls: Calls):
        self.window, self._act, self._calls = window, act, calls
        self._shown = Shown(False, "", None, "", None, "")
        self.pause = Gtk.Button(valign=Gtk.Align.CENTER)
        self.pause.connect("clicked", lambda *_: self._pause())
        self.pause_row = Adw.ActionRow(title="Pause internet")
        self.pause_row.add_suffix(self.pause)

        self.screen_time = ChoiceSetting(screen_time_options(None), self._set_screen_time)
        self.screen_row = Adw.ActionRow(title="Screen time")
        self.screen_row.add_suffix(self.screen_time.field)
        self.screen_row.add_suffix(self.screen_time.button)

        self._build_downtime()
        self.group = Adw.PreferencesGroup(title="Internet")
        for row in (self.pause_row, self.screen_row, self.downtime):
            self.group.add(row)

    def _build_downtime(self) -> None:
        self.downtime = Adw.ExpanderRow(title="Downtime")
        self.down_from = EntryField("No internet from (HH:MM)")
        self.down_until = EntryField("Until (HH:MM)")
        self.days = downtime_day_options("daily")
        self._days_model = Gtk.StringList.new(self.days.labels)
        self.down_days = Adw.ComboRow(title="Days it begins")
        self.down_days.set_model(self._days_model)
        self.set_downtime = Gtk.Button(label="Set", valign=Gtk.Align.CENTER, sensitive=False)
        self.set_downtime.connect("clicked", lambda *_: self._set_downtime())
        self.remove_downtime = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        self.remove_downtime.connect("clicked", lambda *_: self._remove_downtime())
        self.downtime_setting = Setting(self.set_downtime, self._typed_downtime, self._write_downtime)
        for field in (self.down_from, self.down_until):
            field.on_change(self.downtime_setting.offer)
        self.down_days.connect("notify::selected", lambda *_: self.downtime_setting.offer())
        save = Adw.ActionRow(title="Every week, on the days chosen")
        save.add_suffix(self.remove_downtime)
        save.add_suffix(self.set_downtime)
        for row in (self.down_from.widget, self.down_until.widget, self.down_days, save):
            self.downtime.add_row(row)

    def show(self, shown: Shown, start: bool, known: bool = True) -> None:
        """``start``: it is about another device or group now. Not ``known``: its times aren't."""
        self._shown = shown
        if start:
            self.downtime.set_expanded(False)
        self.pause.set_label("Resume" if shown.paused else "Pause")
        self.pause_row.set_subtitle(esc(shown.pause_text))
        for row in (self.screen_row, self.downtime):
            row.set_visible(known)
        self.screen_row.set_subtitle(esc(shown.screen_text))
        minutes, when = shown.screen_time, shown.downtime
        self.screen_time.show(screen_time_options(minutes), screen_time_value(minutes), start)
        self.downtime.set_subtitle(esc(shown.downtime_text))
        self.remove_downtime.set_visible(when is not None)
        self.downtime_setting.show(when or "", start)

    def _pause(self) -> None:
        self._act(self.pause, self._calls.resume if self._shown.paused else self._calls.pause)

    def _set_screen_time(self) -> None:
        value, before, call = self.screen_time.chosen(), self._shown.screen_time, self._calls.screen_time
        undo: Optional[Action] = None
        if value == "off" and before is not None:
            undo = lambda b, who: call(b, who, screen_time_value(before))  # noqa: E731
        self._act(self.screen_time.button, lambda b, who: call(b, who, value), undo=undo)

    def _typed_downtime(self) -> str:
        days = self.days.at(self.down_days.get_selected()).value
        return f"{self.down_from.get_text().strip()}-{self.down_until.get_text().strip()} {days}"

    def _write_downtime(self, when: str) -> None:
        """Show ``when`` ("21:00-07:00 daily"; "": a suggestion) in the fields."""
        times, _, days = (when or "21:00-07:00 daily").partition(" ")
        start, _, end = times.partition("-")
        self.down_from.set_text(start)
        self.down_until.set_text(end)
        if self.days.get(days) is None:  # set with the CLI: offer them
            self.days = downtime_day_options(days)
            self._days_model.splice(0, self._days_model.get_n_items(), self.days.labels)
        self.down_days.set_selected(self.days.index(days))

    def _set_downtime(self) -> None:
        try:
            times = downtime_times(self.down_from.get_text(), self.down_until.get_text())
        except ValueError as exc:
            self.window.toast(str(exc))
            return
        days, call = self.days.at(self.down_days.get_selected()).value, self._calls.downtime
        self._act(self.set_downtime, lambda b, who: call(b, who, times, days))

    def _remove_downtime(self) -> None:
        times, _, days = (self._shown.downtime or "").partition(" ")
        call = self._calls.downtime
        self._act(
            self.remove_downtime, lambda b, who: call(b, who, "off", ""), undo=lambda b, who: call(b, who, times, days)
        )
