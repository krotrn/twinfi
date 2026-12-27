"""Saving every setting to a file, and putting one back."""

from __future__ import annotations

from datetime import date
from typing import List

from gi.repository import Adw

from ..backend import Result
from ..compat import button_row
from ..protocols import Window


class BackupPage:
    """The group on the Settings page about backups."""

    def __init__(self, window: Window):
        self.window = window
        group = Adw.PreferencesGroup(
            title="Backup",
            description="Every profile, device name, limit and password in one file, for safekeeping or for "
            "another computer. Keep it private: your passwords are in it. The usage history isn't.",
        )
        save_row, self.save = button_row("Save a Backup…", self._save, subtitle="Save every setting to a file")
        open_row, self.restore = button_row(
            "Restore a Backup…", self._restore, subtitle="Replace every setting with a file's"
        )
        group.add(save_row)
        group.add(open_row)
        self.groups: List[Adw.PreferencesGroup] = [group]

    def _save(self) -> None:
        made: List[Result] = []

        def work() -> Result:
            result = self.window.backend.make_backup()
            made.append(result)
            return result

        def keep() -> None:
            self.window.save_file(f"twinfi-backup-{date.today().isoformat()}.json", made[-1].stdout, private=True)

        self.window.run_privileged(self.save, work, keep)

    def _restore(self) -> None:
        self.window.open_file(
            lambda text: self.window.run_privileged(
                self.restore, lambda: self.window.backend.restore_backup(text), undo=self.window.backend.undo_restore
            )
        )
