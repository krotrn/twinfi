"""no-password: do the everyday actions in the app without typing the password."""

from __future__ import annotations

from ..core import lock, output
from ..core.errors import UsageError
from ..services import hotspot, nopassword
from .args import Args


def cmd_no_password(args: Args) -> int:
    if args.action in (None, "show"):
        return _show()
    hotspot.require_root("Changing who is asked for the password")
    name = args.username or nopassword.who_ran_it()
    if not name:
        raise UsageError("For which user?", hints=[f"Name them: sudo twinfi no-password {args.action} USER"])
    with lock.command_lock("no-password"):
        if args.action == "on":
            nopassword.allow(name)
            output.ok(f"{name} isn't asked for the password for everyday actions any more.")
            output.hint("Settings, passwords, updates and files still ask.")
        elif nopassword.forbid(name):
            output.ok(f"{name} is asked for the password again.")
        else:
            output.info(f"{name} is asked for the password already.")
    return 0


def _show() -> int:
    names = nopassword.users()
    if names:
        output.info(f"Without a password for everyday actions, in the app: {', '.join(names)}")
        output.hint("Ask again: sudo twinfi no-password off USER")
    else:
        output.info("Everything the app changes asks for the password.")
        output.hint("Not for everyday actions, such as start, stop and pause: sudo twinfi no-password on")
    return 0
