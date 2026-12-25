"""backup and restore: every setting, with the passwords, in one file."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from ..core import lock, output, paths
from ..core.errors import UsageError
from ..services import backup, hotspot
from .args import Args, required
from .files import private_file
from .service import lasting_binary


def cmd_backup(args: Args) -> int:
    hotspot.require_root("Reading the passwords")
    with lock.command_lock("backup"):  # not half of a change
        text = backup.make_checked()
    if args.file == "-":
        output.reveal_document(text.rstrip("\n"))
        return 0
    path = Path(args.file or f"twinfi-backup-{datetime.now():%Y-%m-%d}.json")
    private_file(path, text)
    output.ok(f"Saved every setting to {path}")
    output.warn("Your passwords are in it: keep it where only you can read it.")
    output.info(f"To put them back, here or on another computer: sudo twinfi restore {path}")
    return 0


def cmd_restore(args: Args) -> int:
    hotspot.require_root("Restoring the settings")
    if args.undo:
        text = _read(paths.BEFORE_RESTORE, "There is nothing to undo.")
    elif args.file == "-":
        text = sys.stdin.read(backup.MAX_BYTES)
    else:
        text = _read(Path(required(args.file, "the backup's file")), "There is no such file.")
    with lock.command_lock("restore"):
        schedule, notes = backup.restore(text, args.undo)
        running = hotspot.current() is not None
        notes += hotspot.follow_restored()
    notes += backup.restore_schedule(schedule, lasting_binary)
    output.ok("Restored the settings")
    for note in notes:
        output.warn(note)
    output.info("To have those from before back: sudo twinfi restore --undo")
    if running:
        output.info("Restart the hotspot to apply: sudo twinfi restart")
    return 0


def _read(path: Path, missing: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read(backup.MAX_BYTES)
    except FileNotFoundError:
        raise UsageError(missing) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"Could not read {path}: {getattr(exc, 'strerror', None) or 'it is not text'}") from exc
