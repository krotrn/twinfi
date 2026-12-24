"""How fast the internet connection is, and the hotspot's Wi-Fi to a device; only when asked.

The connection is measured with a download from Cloudflare's speed test. A device needs no
app: it is sent packets nobody listens for, and the radio says how many bytes of them it sent.
"""

from __future__ import annotations

import http.client
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, List, Optional, Union

from ..core.errors import SetupError

HOST = "speed.cloudflare.com"
DOWNLOAD = 50_000_000  # bytes at most
DOWNLOAD_METERED = 10_000_000
DOWNLOAD_SECONDS = 5.0
RAMP_SECONDS = 0.5  # a connection starts slowly: left out, or this share of the download if that is sooner
RAMP_SHARE = 0.3
TIMEOUT = 10.0  # for each step, and for all of it (the app doesn't wait for ever):
DEADLINE = 20.0
DEVICE_BYTES = 20_000_000  # at most; they count as data the device used
DEVICE_RAMP = 0.2, 5_000_000  # seconds, or bytes if sooner: left out too
DEVICE_SECONDS = 1.2
DEVICE_WAIT = 0.3  # for the radio to take the next packet
DISCARD_PORT = 9
PACKET = bytes(1400)


def internet(metered: bool) -> float:
    """The connection's download speed in Mbit/s; SetupError with the reason if it can't be measured."""
    results: List[Union[float, SetupError]] = []

    def run() -> None:
        try:
            results.append(_download(metered))
        except SetupError as exc:
            results.append(exc)

    # A thread, as looking up the name and trying each address have no time limit together.
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(DEADLINE)
    result = results[0] if results else SetupError(f"{HOST}: timed out")
    if isinstance(result, SetupError):
        raise result
    return result


def _download(metered: bool) -> float:
    size = DOWNLOAD_METERED if metered else DOWNLOAD
    request = urllib.request.Request(f"https://{HOST}/__down?bytes={size}", headers={"User-Agent": "twinfi"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return _rate(response.read1, size)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise SetupError(f"{HOST}: {reason}") from exc


def _rate(read: Callable[[int], bytes], size: int) -> float:
    start = time.monotonic()
    ramp, total, now = (start, 0), 0, start
    while now - start < DOWNLOAD_SECONDS:
        part = read(1 << 18)
        now = time.monotonic()
        if not part:
            break
        total += len(part)
        if now - start <= RAMP_SECONDS and total <= RAMP_SHARE * size:
            ramp = now, total
    if total == 0:
        raise SetupError(f"{HOST}: nothing arrived")
    since, before = ramp if total > ramp[1] else (start, 0)
    return mbps(total - before, now - since)


def mbps(count: int, seconds: float) -> float:
    return round(count * 8 / max(seconds, 0.001) / 1e6, 1)


def device(address: str, sent: Callable[[], Optional[int]]) -> Optional[float]:
    """How fast the hotspot sends to the device at ``address``, in Mbit/s. ``sent``: the radio's count of
    bytes sent to it. None if the radio doesn't count, or the device went away."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
        out.settimeout(DEVICE_WAIT)
        try:
            seconds, size = DEVICE_RAMP
            ramp = _send(out, address, seconds, size)
            before, start = sent(), time.monotonic()
            _send(out, address, DEVICE_SECONDS, DEVICE_BYTES - ramp)
            after, end = sent(), time.monotonic()
        except OSError:
            return None
    return mbps(after - before, end - start) if before is not None and after is not None and after > before else None


def _send(out: socket.socket, address: str, seconds: float, size: int) -> int:
    """Send as much as the radio takes, for so long and so many bytes at most; the bytes."""
    end, total = time.monotonic() + seconds, 0
    while total < size and time.monotonic() < end:
        try:
            total += out.sendto(PACKET, (address, DISCARD_PORT))
        except ConnectionRefusedError:
            pass  # the device says nobody listens there: it got the packet
        except TimeoutError:
            pass  # a slow one: the radio is still busy with what it has
    return total
