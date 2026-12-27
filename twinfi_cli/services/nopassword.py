"""Who may do the everyday actions (config/everyday.py) without a password: the rule polkit reads.

The rule is for one action, whose program (``twinfi-everyday``) does nothing else, and for one user while
logged in at this computer: over SSH, or while someone else uses the screen, it asks. It isn't among the
settings: a backup that is restored must not let anyone in.
"""

from __future__ import annotations

import json
import os
import pwd
import re
from pathlib import Path
from typing import List

from ..core import fsutil, paths
from ..core.errors import SetupError, UsageError

ACTION = "com.github.twinfi.everyday"
PROGRAM = "twinfi-everyday"

_RULE = """\
// Made by `twinfi no-password on`; `off` removes it. These users start and stop the hotspot, and pause, limit
// and block devices, without a password while they are logged in at this computer.
polkit.addRule(function(action, subject) {
    if (action.id == "%s" && subject.local && subject.active && %s.indexOf(subject.user) >= 0)
        return polkit.Result.YES;
});
"""

_OLD_RULE = """\
[twinfi's everyday actions, by `twinfi no-password on`]
Identity=%s
Action=%s
ResultAny=auth_admin
ResultInactive=auth_admin
ResultActive=yes
"""


def _rule() -> Path:
    return paths.POLKIT_RULES / "49-twinfi.rules"


def _old_rule() -> Path:
    return paths.POLKIT_OLD_RULES / "50-local.d" / "twinfi.pkla"


def users() -> List[str]:
    """Whom it is on for. The rules themselves are for root and polkit only, so a list says it."""
    try:
        data: object = json.loads(paths.NO_PASSWORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = data.get("users") if isinstance(data, dict) else None
    return [name for name in found if isinstance(name, str)] if isinstance(found, list) else []


def is_on() -> bool:
    """Is it on for who runs this?"""
    names = users()
    if not names:
        return False
    try:
        return pwd.getpwuid(os.getuid()).pw_name in names
    except KeyError:
        return False


def who_ran_it() -> str:
    """Who became root for this: sudo gives the name, pkexec (the app) the number. "" if no one did."""
    try:
        return os.environ.get("SUDO_USER") or pwd.getpwuid(int(os.environ.get("PKEXEC_UID", ""))).pw_name
    except (KeyError, ValueError):
        return ""


def allow(name: str) -> None:
    _check_user(name)
    _check_polkit()
    _write(sorted({*users(), name}))


def forbid(name: str) -> bool:
    """False if it wasn't on for them."""
    names = users()
    if name not in names:
        return False
    names.remove(name)
    if names:
        _write(names)
    else:
        remove()
    return True


def remove() -> None:
    """Everyone types the password again."""
    for path in (_rule(), _old_rule(), paths.NO_PASSWORD):  # the list last: until then `off` tries again
        path.unlink(missing_ok=True)


def _check_user(name: str) -> None:
    try:
        known = bool(name) and pwd.getpwnam(name).pw_uid != 0
    except (KeyError, ValueError):
        known = False
    if not known:
        raise UsageError(f"There is no user {name!r} who would be asked for a password.")
    if not re.fullmatch(r"[\w.][\w.@\\-]*\$?", name):  # the rules' own signs, such as ";"
        raise UsageError(f"polkit's rules can't name the user {name!r}.")


def _check_polkit() -> None:
    if paths.NIXOS.exists():  # its rules are part of the built system
        raise SetupError("twinfi can't do this on NixOS yet.", hints=["The password is asked for as before."])
    try:
        known = PROGRAM in paths.POLKIT_POLICY.read_text(encoding="utf-8")
    except OSError:
        known = False
    if not known or not (paths.POLKIT_RULES.is_dir() or paths.POLKIT_OLD_RULES.is_dir()):
        raise SetupError(
            "This needs polkit, and twinfi installed from a package or with install.sh.",
            hints=["The password is asked for as before."],
        )


def _write(names: List[str]) -> None:
    try:
        if paths.POLKIT_RULES.is_dir():
            fsutil.atomic_write(_rule(), _RULE % (ACTION, json.dumps(names)))
        if paths.POLKIT_OLD_RULES.is_dir():
            fsutil.atomic_write(_old_rule(), _OLD_RULE % (";".join(f"unix-user:{name}" for name in names), ACTION))
        fsutil.atomic_write(paths.NO_PASSWORD, json.dumps({"users": names}) + "\n")
    except OSError as exc:
        raise SetupError(f"Could not write polkit's rule: {exc.strerror or exc}") from exc
