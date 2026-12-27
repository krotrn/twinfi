"""Process-wide mutual exclusion for state-changing commands."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
from pathlib import Path
from typing import IO, Iterator, Optional

from . import paths
from .errors import TwinfiError


@contextmanager
def command_lock(action: str, wait_seconds: float = 10.0) -> Iterator[None]:
    """Serialise start/stop/config/client changes across processes.

    Waits briefly instead of failing immediately, because the GUI, the sleep
    hook and the service can legitimately overlap for a moment.
    """
    lock_path = paths.LOCK_PATH
    lock_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as f:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                flock(f.fileno(), LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TwinfiError(
                        "Another twinfi action is already running.",
                        hints=["Wait for it to finish, then retry."],
                    ) from None
                time.sleep(0.1)
        f.seek(0)
        f.truncate(0)
        f.write(f"pid={os.getpid()} action={action} ts={datetime.now(timezone.utc).isoformat()}\n")
        f.flush()
        try:
            yield
        finally:
            flock(f.fileno(), LOCK_UN)


def is_held(path: Path) -> bool:
    """Whether a process holds the lock of the file ``path``. Anyone may ask, and nothing is locked for it: a
    command that wants the lock just now would take that for another one at work."""
    try:
        number = str(path.stat().st_ino)
        locks = Path("/proc/locks").read_text(encoding="ascii").splitlines()
    except OSError:
        return False
    # 1: FLOCK  ADVISORY  WRITE 2207 00:1a:5123 0 EOF
    found = [line.split() for line in locks]
    return any(each[1] == "FLOCK" and each[5].rpartition(":")[2] == number for each in found if len(each) > 5)


def try_hold(path: Path) -> Optional[IO[str]]:
    """Take ``path``'s lock if no other process holds it: the open file, which holds it until
    closed (or the process ends); None if another has it."""
    f = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - returned open, to hold the lock
    try:
        flock(f.fileno(), LOCK_EX | LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f
