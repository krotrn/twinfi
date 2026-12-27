"""The list of ad and tracking sites: downloaded once, kept in ``paths.AD_LIST``, updated when asked."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import BinaryIO, List, Optional

from ..config import sites
from ..core import fsutil, paths
from ..core.errors import SetupError
from ..schema import AdListJson

# Community-kept, under the MIT licence: ads, tracking and malware.
URL = "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts"
TIMEOUT = 30  # seconds without anything arriving
DEADLINE = 300.0  # for all of it; the app waits longer (backend.AD_LIST_TIMEOUT)
MAX_BYTES = 30_000_000
# Less than this isn't the list, but an error page or a sign-in page of the network.
MIN_NAMES = 1000


def _read(response: BinaryIO) -> bytes:
    """All of it, up to a little over MAX_BYTES, in DEADLINE at most: the app doesn't wait for ever."""
    data, deadline = b"", time.monotonic() + DEADLINE
    while len(data) <= MAX_BYTES:
        part = response.read(65536)
        if not part:
            break
        data += part
        if time.monotonic() > deadline:
            raise SetupError("Downloading the ad list took too long.", hints=["Try again on a faster connection."])
    return data


def _download() -> bytes:
    import http.client  # slow to load, and `twinfi status` needs only what is saved
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(URL, timeout=TIMEOUT) as response:
            expected: Optional[str] = response.headers.get("Content-Length")
            data = _read(response)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise SetupError(f"Could not download the ad list: {reason}", hints=["Check the internet connection."]) from exc
    if len(data) > MAX_BYTES:
        raise SetupError("The ad list is larger than it should be, so it wasn't used.")
    if expected is not None and len(data) != int(expected):
        raise SetupError("The download of the ad list was cut off, so it wasn't used.", hints=["Try again."])
    return data


def parse(text: str) -> List[str]:
    """The names in a hosts file ("0.0.0.0 ads.example.com"). Nothing else gets through: they
    go into dnsmasq's configuration."""
    found = []
    for line in text.splitlines():
        words = line.partition("#")[0].split()
        if len(words) >= 2 and words[0] in ("0.0.0.0", "127.0.0.1"):
            found += [name for name in (word.lower() for word in words[1:]) if sites.is_name(name)]
    return sites.names(name for name in found if name != "localhost.localdomain")


def update() -> int:
    """Download the list; how many names it has. SetupError leaves the old one in place."""
    names = parse(_download().decode("utf-8", "replace"))
    if len(names) < MIN_NAMES:
        raise SetupError("What was downloaded isn't the ad list, so it wasn't used.")
    try:
        fsutil.ensure_data_dir()
        fsutil.atomic_write(paths.AD_LIST, "\n".join([f"# {len(names)}", *names]) + "\n", mode=0o644)
    except OSError as exc:
        raise SetupError(f"Could not save the ad list: {exc}") from exc
    return len(names)


def load() -> List[str]:
    """The names on the saved list; [] without one."""
    try:
        lines = paths.AD_LIST.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    return [name for name in lines if sites.is_name(name)]


def info() -> Optional[AdListJson]:
    """How many names the saved list has and when it was downloaded, without reading it all."""
    try:
        with open(paths.AD_LIST, encoding="utf-8") as f:
            count = int(f.readline(40).strip("# \n"))
            changed = paths.AD_LIST.stat().st_mtime
    except (OSError, ValueError):
        return None
    return {"names": count, "updated_at": datetime.fromtimestamp(changed, timezone.utc).isoformat()}
