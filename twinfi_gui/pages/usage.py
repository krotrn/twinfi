"""Usage tab: how much data was used today, lately and each day, and by which devices."""

from __future__ import annotations

from datetime import date
from typing import Callable, List, Optional, Sequence, Tuple

from gi.repository import Adw, Gtk

from twinfi_cli import units
from twinfi_cli.schema import Detect, Status, UsageDays

from ..compat import button_row, esc
from ..helpers import USAGE_DAYS, DayUse, DeviceUse, daily_usage, day_text, usage_by_device, usage_summary, usage_tiles
from ..protocols import Window
from .charts import ChartCard
from .widgets import Tiles


class UseRow:
    """What a device used, or was used on a day."""

    def __init__(self) -> None:
        self.widget = Adw.ActionRow()
        self.size = Gtk.Label()
        self.size.add_css_class("numeric")
        self.widget.add_suffix(self.size)

    def show(self, title: str, subtitle: str, used: int) -> None:
        self.widget.set_title(esc(title))
        self.widget.set_subtitle(esc(subtitle))
        self.size.set_label(units.data_size(used))


class UsagePage:
    def __init__(self, window: Window):
        self.window = window
        self._data: Optional[Status] = None
        self.failed = False  # could the history not be read, the last time?
        self.empty = Adw.StatusPage(icon_name="network-transmit-receive-symbolic")
        self.page = Adw.PreferencesPage()
        self.tiles = Tiles()
        tiles = Adw.PreferencesGroup()
        tiles.add(self.tiles.widget)
        self.page.add(tiles)
        self.chart = ChartCard()
        self.chart.title.set_label("Data used each day")
        self.days = Adw.ExpanderRow(title="Day by day")
        chart = Adw.PreferencesGroup()
        chart.add(self.chart.widget)
        self.page.add(chart)
        self.devices = Adw.PreferencesGroup(title="By device", description=f"In the last {USAGE_DAYS} days.")
        self.page.add(self.devices)
        table = Adw.PreferencesGroup()
        table.add(self.days)
        self.export_row, self.export = button_row(
            "Export…", self._on_export, subtitle="Save every day kept as a CSV file, for a spreadsheet"
        )
        table.add(self.export_row)
        self.page.add(table)
        self.widget = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.widget.add_named(self.empty, "empty")
        self.widget.add_named(self.page, "usage")
        self._shown: Tuple[Sequence[DayUse], Sequence[DeviceUse]] = ((), ())
        self.device_rows: List[UseRow] = []
        self.day_rows: List[UseRow] = []

    def update(self, data: Optional[Status], detect: Optional[Detect]) -> None:
        self._data = data or self._data  # its names, also while the status can't be read
        self.show(self.window.usage, self._data, date.today())

    def show(self, history: Optional[UsageDays], data: Optional[Status], today: date) -> None:
        days = daily_usage(history or {}, today)
        used = [use for use in reversed(days) if use.used]
        self.widget.set_visible_child_name("usage" if used else "empty")
        self._say_why_empty(history)
        devices = usage_by_device(history or {}, today, data)
        if not used or self._shown == (days, devices):
            return
        self._shown = (days, devices)
        self.tiles.show(usage_tiles(history or {}, today))
        self.chart.bars.show_bars(
            [use.used for use in days],
            [f"{day_text(use.day)}: {units.data_size(use.used)}" for use in days],
            usage_summary(days),
        )
        self.chart.top.set_label(units.data_size(max(use.used for use in days)))
        self.chart.start.set_label(day_text(days[0].day))
        self.chart.end.set_label("Today")

        by_device = [(device.title, device.mac, device.used) for device in devices]
        self._show_rows(self.device_rows, by_device, self.devices.add, self.devices.remove)
        by_day = [(day_text(use.day), "", use.used) for use in used]
        self._show_rows(self.day_rows, by_day, self.days.add_row, self.days.remove)

    def _say_why_empty(self, history: Optional[UsageDays]) -> None:
        if history is not None:
            title, text = "No data yet", "What devices use while the hotspot runs is counted here, day by day."
        elif self.failed:
            title, text = "Usage unavailable", "The usage history could not be read. Try: twinfi usage"
        else:
            title, text = "Reading the usage history…", ""
        self.empty.set_title(title)
        self.empty.set_description(text)

    def _on_export(self) -> None:
        def read(text: Optional[str]) -> None:
            if text is None:
                self.window.toast("The usage history could not be read.")
            else:
                self.window.save_file(f"twinfi-usage-{date.today().isoformat()}.csv", text)

        self.window.run_async(self.window.backend.usage_csv, read, lambda _exc: None)

    @staticmethod
    def _show_rows(
        rows: List[UseRow],
        uses: Sequence[Tuple[str, str, int]],
        add: Callable[[Gtk.Widget], object],
        remove: Callable[[Gtk.Widget], object],
    ) -> None:
        """A row per use (title, subtitle, bytes). Rows are kept, so the focus stays where it is."""
        while len(rows) > len(uses):
            remove(rows.pop().widget)
        for i, use in enumerate(uses):
            if i == len(rows):
                rows.append(UseRow())
                add(rows[i].widget)
            rows[i].show(*use)
