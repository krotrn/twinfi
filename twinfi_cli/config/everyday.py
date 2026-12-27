"""The everyday actions, which `twinfi no-password on` lets a user do without a password.

The app reads this to know what to run them with; ``twinfi-everyday``, which runs as root without asking, does
nothing else. So nothing here may show or change a password, read or write a file the user names, open a port to
the internet, install or remove anything. What isn't listed asks.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Sequence

_NONE: FrozenSet[str] = frozenset()

# "command" or "command action", and the options it may have, spelt like this. They take no others: argparse would
# also know one by its beginning.
_ACTIONS: Dict[str, FrozenSet[str]] = {
    "start": frozenset({"--allow-disconnect"}),
    "stop": _NONE,
    "restart": _NONE,
    "guest off": _NONE,
    "profile use": _NONE,
    "clients disconnect": frozenset({"--block"}),
    "clients downtime": frozenset({"--days"}),
    **{
        f"clients {action}": _NONE
        for action in (
            *("unblock", "limit", "unlimit", "cap", "uncap", "pause", "resume"),
            *("guest", "screentime", "address", "name"),
        )
    },
    **{
        f"groups {action}": _NONE
        for action in ("add", "remove", "pause", "resume", "downtime", "screentime", "block", "unblock")
    },
    "sites block": frozenset({"--device"}),
    "sites unblock": frozenset({"--device"}),
    "sites ads": _NONE,
    "vpn on": frozenset({"--only", "--all"}),
    "vpn connect": frozenset({"--log"}),
    **{f"vpn {action}": _NONE for action in ("off", "add", "remove", "disconnect")},
}


def is_everyday(argv: Sequence[str]) -> bool:
    """Is ``twinfi ARGV`` one of them? Only if every word of it is known to be harmless."""
    if not argv:
        return False
    options = _ACTIONS.get(argv[0])
    if options is not None:  # no action, and nothing but options
        return all(word in options for word in argv[1:])
    options = _ACTIONS.get(" ".join(argv[:2]))
    if options is None:
        return False
    words = argv[2:]
    if "--" in words:  # after it, a name may begin with "-"
        words = words[: words.index("--")]
    return all(word in options for word in words if word.startswith("-"))
