"""Blocked sites: a list to add to and remove from, for everyone or one device, and the ad blocker."""

from __future__ import annotations

from typing import Callable, Dict, List, NamedTuple, Optional, Sequence

from gi.repository import Adw, Gtk

from twinfi_cli.config import sites
from twinfi_cli.schema import Status

from ..backend import Result, TwinfiBackend
from ..compat import EntryField, describe, esc, switch_row
from ..helpers import ad_list_text, blocked_sites, other_profile_runs, site_options, sites_problem, typed_site
from ..protocols import Window

ACTIVE = "notify::active"


class SiteCalls(NamedTuple):
    """Blocking sites, and stopping that for one, for whom a list is."""

    block: Callable[[List[str]], Result]
    unblock: Callable[[str], Result]


def device_sites(backend: TwinfiBackend, mac: Optional[str]) -> SiteCalls:
    """For the device ``mac``, or (None) everyone."""
    return SiteCalls(lambda chosen: backend.block_sites(chosen, mac), lambda site: backend.unblock_site(site, mac))


class SiteList:
    """The sites blocked for a device, a group or everyone, each with a button to remove it; ``calls``
    gives what changes them for whomever the list shows now."""

    def __init__(self, window: Window, title: str, about: str, calls: Callable[[], SiteCalls]):
        self.window, self._calls = window, calls
        self.group = Adw.PreferencesGroup(title=title, description=about)
        self.options = site_options([])
        self._model = Gtk.StringList.new(self.options.labels)
        self.choice = Adw.ComboRow(title="Block")
        self.choice.set_model(self._model)
        self.site = EntryField("Its name, such as example.com")
        self.site.on_change(self._offer)
        self.site.on_activate(self._block)
        self.choice.connect("notify::selected", lambda *_: self._offer())
        self.add = Gtk.Button(label="Block", valign=Gtk.Align.CENTER, sensitive=False)
        self.add.connect("clicked", lambda *_: self._block())
        add_row = Adw.ActionRow(title="Everything under it is blocked too")
        add_row.add_suffix(self.add)
        self.form = Adw.ExpanderRow(title="Block a site or an app")
        for row in (self.choice, self.site.widget, add_row):
            self.form.add_row(row)
        self.group.add(self.form)
        self.rows: Dict[str, Adw.ActionRow] = {}
        self.buttons: Dict[str, Gtk.Button] = {}

    def show(self, blocked: Sequence[str], start: bool = False) -> None:
        """``start``: the list is another device's now, so nothing typed for the last one stays."""
        options = site_options(blocked)
        if options.labels != self.options.labels:
            chosen = self._chosen()
            self.options = options
            self._model.splice(0, self._model.get_n_items(), options.labels)
            self.choice.set_selected(options.index(chosen))
        if start:
            self.form.set_expanded(False)
            self.choice.set_selected(0)
            self.site.set_text("")
        for gone in [each for each in self.rows if each not in blocked]:
            self.group.remove(self.rows.pop(gone))
            self.buttons.pop(gone)
        for each in blocked:
            if each not in self.rows:
                self._add_row(each)
        self._offer()

    def _add_row(self, site: str) -> None:
        button = Gtk.Button(label="Unblock", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._unblock(site))
        title = sites.title(site)
        describe(button, f"Unblock {title}")
        row = Adw.ActionRow(title=esc(title))
        row.add_suffix(button)
        self.rows[site], self.buttons[site] = row, button
        self.group.add(row)

    def _chosen(self) -> str:
        return self.options.at(self.choice.get_selected()).value

    def _offer(self) -> None:
        service = self._chosen()
        self.site.widget.set_visible(not service)
        self.add.set_sensitive(bool(service or self.site.get_text().strip()))

    def _block(self) -> None:
        try:
            site = self._chosen() or typed_site(self.site.get_text())
        except ValueError as exc:
            self.window.toast(str(exc))
            return
        calls = self._calls()

        def done() -> None:
            self.site.set_text("")
            self.choice.set_selected(0)
            self.form.set_expanded(False)

        self.window.run_privileged(self.add, lambda: calls.block([site]), done)

    def _unblock(self, site: str) -> None:
        calls = self._calls()
        self.window.run_privileged(self.buttons[site], lambda: calls.unblock(site), undo=lambda: calls.block([site]))


class SitesPage:
    """The groups on the Settings page about sites: ads, and what is blocked for everyone."""

    def __init__(self, window: Window):
        self.window = window
        self._updating = False
        self.ads_row, self.ads = switch_row("Block ads and trackers")
        self.ads.connect(ACTIVE, lambda *_: self._on_ads())
        self.update_row = Adw.ActionRow(title="Ad list")
        self.update_list = Gtk.Button(label="Update", valign=Gtk.Align.CENTER)
        self.update_list.connect("clicked", lambda *_: self._on_update())
        self.update_row.add_suffix(self.update_list)
        self.note = Adw.ActionRow(title="Not on this hotspot", visible=False)
        self.note.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        ads = Adw.PreferencesGroup(title="Ads", description="For every device, in every app and browser.")
        for row in (self.note, self.ads_row, self.update_row):
            ads.add(row)
        self.everyone = SiteList(
            window,
            "Sites blocked for everyone",
            "To block one for a device alone, open the device's page.",
            lambda: device_sites(window.backend, None),
        )
        self.groups: List[Adw.PreferencesGroup] = [ads, self.everyone.group]

    def show(self, data: Status) -> None:
        self._updating = True
        try:
            self.ads.set_active(data["config"]["block_ads"])
        finally:
            self._updating = False
        self.update_row.set_visible(data["ad_list"] is not None or data["config"]["block_ads"])
        self.update_row.set_subtitle(ad_list_text(data["ad_list"]))
        self.ads_row.set_subtitle("" if data["ad_list"] else "Downloads a list of ad sites first (about 3 MB)")
        problem = sites_problem(data)
        self.note.set_visible(problem is not None)
        for part in (self.ads_row, self.update_row, self.everyone.group):
            part.set_sensitive(not other_profile_runs(data))
        self.note.set_subtitle(problem or "")
        self.everyone.show(blocked_sites(data, None))

    def _on_ads(self) -> None:
        if self._updating:
            return
        on = self.ads.get_active()
        self.window.run_privileged(self.ads, lambda: self.window.backend.block_ads(on))

    def _on_update(self) -> None:
        self.window.run_privileged(self.update_list, self.window.backend.update_ad_list)
