"""systemd-networkd kept off the hotspot's interfaces, where it runs.

Set to configure every interface, or every Wi-Fi one (``Type=wlan``), it configures the hotspot's
too, and first removes the address that twinfi gave it: devices join, and get no address.
"""

from __future__ import annotations

from pathlib import Path

from ..core import fsutil, paths, shell


def conf_path() -> Path:
    # Of the files that match an interface, networkd takes the first by name.
    return paths.NETWORKD_RUNTIME_DIR / "00-twinfi.network"


def keep_away(*ifaces: str) -> None:
    """Must run before the interfaces exist, as nm.keep_away must."""
    if not _runs():
        return
    text = "# Written by twinfi while a hotspot runs; removed on stop.\n"
    text += f"[Match]\nName={' '.join(ifaces)}\n\n[Link]\nUnmanaged=yes\n"
    fsutil.atomic_write(conf_path(), text, mode=0o644)
    shell.run(["networkctl", "reload"])


def release() -> None:
    if conf_path().exists():
        fsutil.remove(conf_path())
        if _runs():
            shell.run(["networkctl", "reload"])


def _runs() -> bool:
    """Asked first, because networkctl may start it."""
    return shell.run(["systemctl", "is-active", "--quiet", "systemd-networkd.service"]).ok
