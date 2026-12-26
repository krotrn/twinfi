"""A problem report: what a developer needs to see, without who and where it is from.

It is for when things don't work, so nothing here may keep the rest from being told: a part that
fails says so in its place, and no lock is taken that a stuck command may hold.
"""

from __future__ import annotations

import json
import os
import platform
import pwd
import re
import sys
import time
from functools import partial
from pathlib import Path
from typing import Callable, Iterable, List, NamedTuple, Sequence, Set, Tuple

from .. import __version__
from .. import state as state_store
from ..config import store
from ..core import paths, shell
from ..core.errors import TwinfiError
from ..schema import Settings
from . import detect, installation, overview, vpnfiles
from .autostart import detect_init
from .redact import Redactor

COMMAND_SECONDS = 10.0
ENOUGH_SECONDS = 90.0  # then no more parts are begun
MAX_LINES = 400  # of each log; the last ones
OS_RELEASE = Path("/etc/os-release")
INTRO = f"""twinfi problem report
Passwords, and the names and addresses of networks, devices and people, are taken out:
<network 1> is the same network everywhere. Read it before you share it.
Attach it to an issue at https://github.com/{installation.REPO}/issues"""

_TOOLS = (
    ("hostapd", "-v"),
    ("dnsmasq", "--version"),
    ("wpa_supplicant", "-v"),
    ("nmcli", "--version"),
    ("iw", "--version"),
    ("ip", "-V"),
    ("nft", "--version"),
    ("iptables", "--version"),
    ("firewall-cmd", "--version"),
)
_COMMANDS: Tuple[Tuple[str, ...], ...] = (
    ("iw", "dev"),
    ("iw", "reg", "get"),
    ("iw", "phy"),
    ("rfkill", "list"),
    ("nmcli", "device", "status"),
    ("ip", "address"),
    ("ip", "route"),
    ("ip", "rule"),
    ("nft", "list", "ruleset"),
    ("iptables-save",),
    ("ip6tables-save",),
)
_NAMES_NO_ONE = _COMMANDS[1:4]
_WIFI_IN_KERNEL_LOG = re.compile(
    r"80211|wlan|wifi|wi-fi|firmware|regulatory|iwl|ath\d+k|brcm|mt7\d|mt76|rtw|rtl8|rt2", re.IGNORECASE
)
_JOURNAL = ("journalctl", "-b", "--no-hostname", "--no-pager", "-q", "-o", "short-monotonic")


class Part(NamedTuple):
    title: str
    tell: Callable[[], str]
    names_no_one: bool = False  # it can be told when twinfi doesn't know which names to take out


def make() -> str:
    """The report (root: it reads the logs, and the passwords, to take them out)."""
    unknown = ""
    hide = Redactor()
    try:
        hide = Redactor(_passwords())
        for kind, names in _names():
            hide.add(kind, *names)
    except (TwinfiError, OSError, ValueError) as exc:
        unknown = f"(left out: twinfi couldn't read which names to take out: {exc})"
    enough = time.monotonic() + ENOUGH_SECONDS
    told: List[str] = []
    for part in _parts():
        if unknown and not part.names_no_one:
            text = unknown
        elif told and time.monotonic() >= enough:
            text = "(left out: the parts before it took too long)"
        else:
            text = _told(part.tell)
        told.append(f"===== {part.title} =====\n{text}")
    everything = "\n\n".join(told)
    hide.learn(everything)
    return f"{INTRO}\n\n{hide(everything)}\n"


def _parts() -> List[Part]:
    """What says most comes first: a computer where commands hang may not get to the last."""
    return [
        Part("system", _system, names_no_one=True),
        Part("log", lambda: _last_lines(_log())),
        Part("journal", _journal),
        Part("kernel", lambda: _last_lines(_kernel(_cards()))),
        Part("detect", lambda: json.dumps(detect.report().to_dict(), indent=2, ensure_ascii=False)),
        Part("status", lambda: json.dumps(overview.status(), indent=2, ensure_ascii=False)),
        *(Part(" ".join(argv), partial(_output, argv), names_no_one=argv in _NAMES_NO_ONE) for argv in _COMMANDS),
        Part(str(paths.RUN_DIR), lambda: "\n".join(sorted(os.listdir(paths.RUN_DIR))), names_no_one=True),
    ]


def _told(tell: Callable[[], str]) -> str:
    try:
        return tell().strip("\n") or "(nothing)"
    except TwinfiError as exc:
        return f"(failed: {exc.message})"
    except FileNotFoundError:
        return "(there is none)"
    except Exception as exc:  # noqa: BLE001 - a bug here is worth reporting too
        return f"(failed: {type(exc).__name__}: {exc})"


def _last_lines(text: str) -> str:
    lines = text.splitlines()
    left_out = len(lines) - MAX_LINES
    return "\n".join([f"({left_out} earlier lines left out)", *lines[left_out:]]) if left_out > 0 else text


def _system() -> str:
    damaged = [*store.damaged(), *([paths.STATE_PATH] if state_store.damaged() else [])]
    facts = [
        ("twinfi", f"{__version__} ({installation.detect().method})"),
        ("system", _distribution()),
        ("kernel", f"{platform.release()} {platform.machine()}"),
        ("python", sys.version.split()[0]),
        ("init", detect_init()),
        *((tool, _version(tool, option)) for tool, option in _TOOLS),
        *(("damaged", str(path)) for path in damaged),
    ]
    return "\n".join(f"{name}: {value}" for name, value in facts)


def _distribution() -> str:
    try:
        found = re.search(r'^PRETTY_NAME="?([^"\n]+)', OS_RELEASE.read_text(encoding="utf-8"), re.MULTILINE)
    except OSError:
        found = None
    return found.group(1) if found else "unknown"


def _version(tool: str, option: str) -> str:
    if not shell.have(tool):
        return "not installed"
    result = shell.run([tool, option], timeout=COMMAND_SECONDS)  # some print it on stderr, or exit with 1
    return next(iter((result.stdout or result.stderr).strip().splitlines()), "installed")


def _output(argv: Sequence[str]) -> str:
    result = shell.run(argv, timeout=COMMAND_SECONDS)
    return result.stdout if result.ok else f"(failed: {result.message()})"


def _log() -> str:
    """twinfi's log, a line for each message rather than JSON."""
    lines: List[str] = []
    for line in paths.LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-MAX_LINES * 2 :]:
        try:
            entry: object = json.loads(line)
        except ValueError:
            entry = None
        said = [str(value) for key, value in entry.items() if key != "event"] if isinstance(entry, dict) else [line]
        lines += " ".join(said).splitlines()
    return "\n".join(lines)


def _journal() -> str:
    """What twinfi's services said since the computer started, and what NetworkManager made of it."""
    units = [arg for unit in ("twinfi*", "NetworkManager", "wpa_supplicant") for arg in ("-u", unit)]
    return _output([*_JOURNAL, "-n", str(MAX_LINES), *units])


def _cards() -> List[str]:
    return [link.parent.name for link in paths.SYSFS_NET.glob("*/phy80211")]  # iw may hang


def _kernel(cards: Iterable[str]) -> str:
    """What the kernel said about Wi-Fi: a card's firmware may have crashed."""
    names = set(cards)
    result = shell.run([*_JOURNAL, "-k"], timeout=COMMAND_SECONDS)
    if not result.ok:
        return f"(failed: {result.message()})"
    lines = result.stdout.splitlines()
    return "\n".join(line for line in lines if _WIFI_IN_KERNEL_LOG.search(line) or any(n in line for n in names))


# ── what to take out ──────────────────────────────────────────────────────────


def _passwords() -> Set[str]:
    config, join = store.load(), state_store.load_join()
    found = {profile["password"] for profile in config["profiles"].values()}
    for name in config["profiles"]:
        found |= {*store.load_people(name).values(), store.load_guest(name).get("password")}
    return {password for password in (*found, join["password"] if join else None) if password}


def _names() -> List[Tuple[str, List[str]]]:
    config, join = store.load(), state_store.load_join()
    profiles = config["profiles"]
    networks = [join["ssid"]] if join else []
    names = [*config["device_names"].values(), *profiles]
    sites: List[str] = []
    for name, settings in profiles.items():
        networks += [settings["ssid"], settings["guest_ssid"] or "", store.load_guest(name).get("ssid", "")]
        names += [*(settings["people"] or []), *(settings["device_groups"] or {})]
        sites += _sites(settings)
    networks += _saved_networks()
    vpns = vpnfiles.imported()
    computer = platform.node()
    names += [computer, computer.split(".")[0], _user()]
    return [
        ("network", networks),
        ("name", names),
        ("site", [*sites, *(server for vpn in vpns for server in vpn.servers)]),
        ("vpn", [vpn.name for vpn in vpns]),
    ]


def _saved_networks() -> List[str]:
    """NetworkManager's connections, but not those named after an interface, which the reader needs."""

    def ask(field: str, *of: str) -> List[str]:
        argv = ["nmcli", "-e", "no", "-g", field, "connection", *of]
        return shell.run(argv, timeout=COMMAND_SECONDS).stdout.splitlines()

    saved = [line.rsplit(":", 2) for line in ask("NAME,UUID,TYPE")]
    interfaces = {link.name for link in paths.SYSFS_NET.glob("*")}
    names = [name for name, _, _ in saved if name not in interfaces]
    wifi = [uuid for _, uuid, kind in saved if kind == "802-11-wireless"]
    return [*names, *(ask("802-11-wireless.ssid", "show", *wifi) if wifi else [])]


def _user() -> str:
    """Who ran it: sudo gives the name, pkexec (the app) the number."""
    try:
        return os.environ.get("SUDO_USER") or pwd.getpwuid(int(os.environ.get("PKEXEC_UID", ""))).pw_name
    except (KeyError, ValueError):
        return ""


def _sites(settings: Settings) -> List[str]:
    """The sites it blocks; services, such as "tiktok", tell nothing."""
    lists = [
        settings["blocked_sites"],
        *(settings["client_blocked_sites"] or {}).values(),
        *(group["blocked_sites"] for group in (settings["device_groups"] or {}).values()),
    ]
    return [site for sites in lists for site in sites or [] if "." in site]
