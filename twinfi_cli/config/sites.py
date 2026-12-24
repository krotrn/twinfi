"""Sites to block, by name: "example.com" (and everything under it), or a service made of several.

Shared with the app, like :mod:`.validate`: names only, no files and no network.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, NamedTuple, Set, Tuple

from ..core.errors import UsageError

_NAME = re.compile(r"(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


# "gov.uk" and the like: a site can be www.gov.uk, but everything under gov.uk isn't that site.
_SUFFIX = re.compile(r"(ac|co|com|edu|go|gob|gouv|gov|gv|mil|ne|net|nic|or|org)\.[a-z]{2}")
_CHANGED = {"ß", "ς", "\u200c", "\u200d"}


class Service(NamedTuple):
    title: str
    sites: Tuple[str, ...]


# Services whose app keeps working if only their main site is blocked: blocked together, by name.
SERVICES: Dict[str, Service] = {
    "discord": Service(
        "Discord", ("discord.com", "discord.gg", "discordapp.com", "discordapp.net", "discord.media", "discordcdn.com")
    ),
    "facebook": Service("Facebook", ("facebook.com", "facebook.net", "fbcdn.net", "fb.com", "messenger.com")),
    "instagram": Service("Instagram", ("instagram.com", "cdninstagram.com", "ig.me")),
    "netflix": Service("Netflix", ("netflix.com", "netflix.net", "nflxvideo.net", "nflximg.net", "nflxso.net")),
    "roblox": Service("Roblox", ("roblox.com", "rbxcdn.com", "rbx.com")),
    "snapchat": Service("Snapchat", ("snapchat.com", "snap.com", "sc-cdn.net", "snapkit.com", "sc-gw.com")),
    "tiktok": Service(
        "TikTok",
        ("tiktok.com", "tiktokv.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.us", "ttwstatic.com"),
    ),
    "twitch": Service("Twitch", ("twitch.tv", "ttvnw.net", "jtvnw.net", "twitchcdn.net")),
    "youtube": Service(
        "YouTube",
        (
            "youtube.com",
            "youtu.be",
            "youtube-nocookie.com",
            "youtubei.googleapis.com",
            "youtube.googleapis.com",
            "googlevideo.com",
            "ytimg.com",
        ),
    ),
}


def is_name(text: str) -> bool:
    """Is ``text`` a site's name as DNS has it, such as "ads.example.com"? An address isn't."""
    return _NAME.fullmatch(text) is not None and not text.rpartition(".")[2].isdigit()


def site(text: str) -> str:
    """What was typed or pasted as a site ("https://www.Example.com/page") or a service ("TikTok")."""
    name = text.strip().lower()
    if name in SERVICES:
        return name
    name = re.sub(r"^[a-z][a-z0-9+.-]*://", "", name)
    name = re.split(r"[/?#]", name, maxsplit=1)[0].rpartition("@")[2].partition(":")[0].strip(".")
    if name.startswith("www.") and name.count(".") > 1 and not _SUFFIX.fullmatch(name[4:]):
        name = name[4:]
    if _CHANGED & set(name):  # Python's older rules would make another site of it
        raise UsageError(f"Give {name!r} as browsers write it, in the form xn--….")
    try:
        name = name.encode("idna").decode("ascii") if not name.isascii() else name
    except UnicodeError:
        name = ""
    if not is_name(name):
        raise UsageError(
            f"{text.strip()!r} isn't a site.",
            hints=[f"Give a name such as example.com, or one of: {', '.join(SERVICES)}"],
        )
    return name


def title(name: str) -> str:
    """A blocked site for people to read: "TikTok", "example.com"."""
    return SERVICES[name].title if name in SERVICES else name


def names(chosen: Iterable[str]) -> List[str]:
    """The DNS names ``chosen`` (as :func:`site` returns them) stand for, without those under another."""
    found = {name for each in chosen for name in (SERVICES[each].sites if each in SERVICES else (each,))}
    return sorted(name for name in found if not _parents(name) & found)


def _parents(name: str) -> Set[str]:
    parts = name.split(".")
    return {".".join(parts[i:]) for i in range(1, len(parts) - 1)}
