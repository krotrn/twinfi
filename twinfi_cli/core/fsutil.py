"""Crash-safe file writes."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Optional

from . import paths, selinux


def ensure_data_dir() -> None:
    if not paths.DATA_DIR.is_dir():
        paths.DATA_DIR.mkdir(parents=True)
        paths.DATA_DIR.chmod(0o755)  # `twinfi usage` and `status` read it without root, whatever the umask


def atomic_write(path: Path, text: str, mode: int = 0o644, label: Optional[str] = None) -> None:
    """Write ``text`` so readers see either the old or the new file, never a torn one.

    The temporary file is created next to the target (same filesystem, so the
    rename is atomic) with a random name and ``O_EXCL`` semantics, which also
    makes this safe in directories other users can write to.

    ``label``: the SELinux type of a file that a confined program reads (core/selinux.py).
    """
    import tempfile  # slow to load, and only what changes something needs it

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:  # owns fd from here: closed on any error
            os.fchmod(f.fileno(), mode)
            if label is not None:
                selinux.label(f.fileno(), label)  # before the rename: no one finds it without
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass  # the temp file was never created or is already gone
        raise


def copy_new(path: Path, copy: Path, mode: int = 0o600) -> None:
    """Copy ``path`` to ``copy``, which isn't there yet: whole and on the disk, or OSError and no copy."""
    data = path.read_bytes()
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        directory = os.open(copy.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)  # its name too
        finally:
            os.close(directory)
    except BaseException:
        remove(copy)
        raise


def remove(path: Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass  # already absent, which is the goal


def only_root_can_replace(path: Path) -> bool:
    """Whether no one but root can change what ``path`` leads to: each directory on the way, and
    each link followed, is root's. What root runs by itself, at boot say, must be such a path."""
    ahead = list(reversed(Path(os.path.abspath(path)).parts))
    here = Path()
    for _ in range(200):  # links can go round in circles
        if not ahead:
            return True
        part = ahead.pop()
        if part == "..":
            here = here.parent
            continue
        here /= part
        try:
            found = os.lstat(here)
            target = os.readlink(here) if stat.S_ISLNK(found.st_mode) else None
        except OSError:
            return False
        if found.st_uid != 0:
            return False
        if target is not None:
            here = here.parent
            ahead += reversed(Path(target).parts)  # an absolute one starts at / again
            continue
        # In a sticky directory, others can't replace what isn't theirs.
        shared = stat.S_ISDIR(found.st_mode) and found.st_mode & stat.S_ISVTX
        if found.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not shared:
            return False
    return False
