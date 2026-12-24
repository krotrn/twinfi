"""Writing the files a command makes for whoever ran it."""

from __future__ import annotations

import os
from pathlib import Path

from ..core import output
from ..core.errors import TwinfiError, UsageError


def private_file(path: Path, text: str) -> None:
    """Write a new file only its owner can read: whoever ran sudo."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise UsageError(f"{path} exists already. Give another name.") from None
    except OSError as exc:
        raise TwinfiError(f"Could not write {path}: {exc.strerror}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            _give_to_sudo_user(f.fileno())
    except OSError as exc:  # a full disk
        path.unlink()
        raise TwinfiError(f"Could not write {path}: {exc.strerror}") from exc


def _give_to_sudo_user(fd: int) -> None:
    uid, gid = os.environ.get("SUDO_UID", ""), os.environ.get("SUDO_GID", "")
    if uid.isdecimal() and gid.isdecimal():
        try:
            os.fchown(fd, int(uid), int(gid))
        except OSError:  # a USB stick's file system may have no owners
            output.warn("The file belongs to root: its file system wouldn't give it to you.")
