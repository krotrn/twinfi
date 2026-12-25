"""The ports programs on this computer answer on."""

from __future__ import annotations

import time
from pathlib import Path

from ..core import paths


def in_use(port: int, protocol: str) -> bool:
    """Does a program on this computer answer on ``port``, for other computers too?"""
    for name in (protocol, f"{protocol}6"):
        try:
            lines = Path(paths.PROC_NET, name).read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4:
                continue
            address, _, local_port = fields[1].partition(":")
            open_ = fields[3] == ("0A" if protocol == "tcp" else "07")  # listening; for UDP, not connected
            loopback = address.endswith("7F") and len(address) == 8 or address == "00000000000000000000000001000000"
            if open_ and not loopback and int(local_port, 16) == port:
                return True
    return False


def wait_until_used(port: int, protocol: str, timeout: float = 3.0) -> bool:
    """Whether a program answers on ``port``, or does soon."""
    deadline = time.monotonic() + timeout
    while not in_use(port, protocol):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True
