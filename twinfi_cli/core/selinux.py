"""SELinux labels for the files that confined programs read.

Fedora's and openSUSE's policies confine hostapd and dnsmasq, which may read only files with
certain labels. A file twinfi makes in its own directory gets that directory's, ``var_run_t``,
which neither may open. So twinfi gives such a file the label the policy already has for that
program's files. Without SELinux nothing here does anything.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Union

from . import output, paths

HOSTAPD = "hostapd_var_run_t"
DNSMASQ = "dnsmasq_var_run_t"

_ATTRIBUTE = "security.selinux"
# dnsmasq gives the reason; hostapd says only that it couldn't open its configuration.
_DENIED = re.compile(r"permission denied|could not open configuration file", re.IGNORECASE)


def enabled() -> bool:
    return (paths.SELINUX_DIR / "enforce").exists()


def enforcing() -> bool:
    try:
        return (paths.SELINUX_DIR / "enforce").read_text(encoding="ascii").strip() == "1"
    except OSError:
        return False


def label(target: Union[int, Path], kind: str) -> None:
    """Give ``target`` (a path or an open file) the type ``kind``; the rest of its label stays.

    Never fails: a policy without that type, or one that forbids this, may not confine the program either.
    """
    if not enabled():
        return
    try:
        user, role, _, *level = os.getxattr(target, _ATTRIBUTE).rstrip(b"\0").decode("ascii").split(":", 3)
        os.setxattr(target, _ATTRIBUTE, ":".join([user, role, kind, *level]).encode("ascii") + b"\0")
    except (OSError, ValueError) as exc:
        output.dbg("Could not set an SELinux label", kind=kind, reason=str(exc))


def explain(logs: str) -> str:
    """What to add to the message about a program that didn't start, if ``logs``, its own, look like SELinux's doing.

    Part of the message, not a hint: when another method is tried next, only the message is shown and logged.
    """
    if not (enforcing() and _DENIED.search(logs)):
        return ""
    return " SELinux may have kept it from a file; this shows what was denied: sudo ausearch -m AVC -ts recent"
