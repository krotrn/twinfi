"""Every ``twinfi COMMAND``, declared once: its help, options, handler and required tools.

:mod:`twinfi_cli.cli` turns these into the command line; ``completion`` reads
the same parser. Handlers are named, not imported, so a command loads only
its own code.
"""

from __future__ import annotations

import argparse
import importlib
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Tuple

from .. import __version__
from ..config import validate
from .args import Args

EPILOG = """
examples:
  twinfi detect                         what your WiFi card can do
  sudo twinfi start                     start (keeps WiFi when the card allows it)
  sudo twinfi start --allow-disconnect  also allow modes that drop WiFi
  sudo twinfi stop
  sudo twinfi restart                   apply changed settings
  twinfi status | twinfi clients
  sudo twinfi config --set ssid=MyHotspot
  sudo twinfi config --password-stdin
  sudo twinfi enable                    start at boot, recover after sleep
  sudo twinfi schedule 08:00-23:00      start and stop it every day
  sudo twinfi update                    update to the latest release
  sudo twinfi uninstall                 remove twinfi and its settings
"""


Handler = Callable[[Args], int]


@dataclass(frozen=True)
class Command:
    """One ``twinfi COMMAND``: everything about it is declared here, in :data:`COMMANDS`."""

    name: str
    help: str
    # "module:function" in twinfi_cli.cmd, imported only when the command runs,
    # so `twinfi status` (which the app runs every few seconds) loads only its own code.
    handler: str
    arguments: Optional[Callable[[argparse.ArgumentParser], None]] = None  # adds its options
    tools: Tuple[str, ...] = ()  # needed to work at all, checked up front for a clear message
    aliases: Tuple[str, ...] = ()
    # Does it, called like this, change settings or the hotspot that runs? Then cli.main first makes sure that
    # the settings aren't lost, and hotspot.changing() again. (A start has its own rules: lifecycle.make_way and
    # refuse_without_settings.) It has no default: whoever adds a command has to say.
    changes: Callable[[Args], bool] = field(kw_only=True)


def _never(args: Args) -> bool:
    return False


def _always(args: Args) -> bool:
    return True


def _but(*reads: str) -> Callable[[Args], bool]:
    """Each action changes something, also one added later, but none, "list" and ``reads``."""
    return lambda args: args.action not in (None, "list", *reads)


def _status_changes(args: Args) -> bool:
    return any(old is not None for old in (args.disconnect, args.limit_client, args.limit_kbps, args.use_profile))


# Without a device, they list what is set.
_CLIENT_LISTS = ("name", "guest", "downtime", "screentime", "address", "forward")


def _clients_changes(args: Args) -> bool:
    return _but()(args) and not (args.action in _CLIENT_LISTS and args.client is None)


def _sites_changes(args: Args) -> bool:
    return _but()(args) and not (args.action == "ads" and args.switch is None)


def _config_changes(args: Args) -> bool:
    return bool(args.assignments) or args.password_stdin or args.generate_password


def _json_option(p: argparse._ActionsContainer, within: bool = False) -> None:
    """``within``: an action of a command that has the option too, whose value it would else reset."""
    default = argparse.SUPPRESS if within else False
    p.add_argument("--json", action="store_true", default=default, help="Machine-readable output")


def _sites_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action")
    actions.add_parser("list", help="What is blocked (default)")
    for name, text in (
        ("block", "Block a site, or a service such as tiktok"),
        ("unblock", "Stop blocking it (all: every one)"),
    ):
        c = actions.add_parser(name, help=text)
        c.add_argument("sites", metavar="site", nargs="+")
        c.add_argument("--device", help="for this device alone: its name, MAC or address")
    c = actions.add_parser("ads", help="Block ads and trackers (update: download the list again)")
    c.add_argument("switch", nargs="?", metavar="on|off|update")


def _people_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action")
    actions.add_parser("list", help="Who has a password of their own, and their devices (default)")
    for name, text in (
        ("add", "Give someone a password of their own"),
        ("show", "Show it again, with a QR code"),
        ("remove", "Make it stop working; only their devices are disconnected"),
    ):
        c = actions.add_parser(name, help=text)
        c.add_argument("name", help="who it is for, such as Ana or TV")
        if name != "remove":
            _json_option(c)
        if name == "add":
            c.add_argument("--password-stdin", action="store_true", help="Read it from stdin (default: a random one)")


def _groups_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action")
    actions.add_parser("list", help="The groups, their devices and limits (default)")
    for name, text in (
        ("add", "Put devices in a group, made if there is none; a device is in one at most"),
        ("remove", "Take devices out of a group; without any, delete it"),
        ("pause", "Take their internet until resumed; they stay connected"),
        ("resume", "Give their internet back"),
        ("downtime", "Set when they have no internet each week"),
        ("screentime", "Set how long each has internet a day"),
        ("block", "Block sites for them: a name such as example.com, or a service such as tiktok"),
        ("unblock", "Stop blocking sites for them (all: every one)"),
    ):
        c = actions.add_parser(name, help=text)
        c.add_argument("name", help="the group, such as Kids")
        if name in ("add", "remove"):
            c.add_argument("devices", metavar="device", nargs="*", help="a device's name, MAC or address")
        elif name == "downtime":
            c.add_argument("window", metavar="HH:MM-HH:MM", help="such as 21:00-07:00; off: none")
            c.add_argument("days", nargs="?", help="days it begins, such as mon-fri (default: daily)")
        elif name == "screentime":
            c.add_argument("length", help="such as 90m or 2h; off: no limit")
        elif name in ("block", "unblock"):
            c.add_argument("sites", metavar="site", nargs="+")


def _guest_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action")
    actions.add_parser("list", help="The guest network, and the devices on it (default)")
    on = actions.add_parser("on", help="Turn it on, or give it another name or password")
    on.add_argument("name", nargs="?", help="its name (default: the last one, or the hotspot's with Guest after it)")
    on.add_argument("--password-stdin", action="store_true", help="Read its password from stdin")
    _json_option(on)
    _json_option(actions.add_parser("show", help="Show its password, with a QR code"))
    actions.add_parser("off", help="Turn it off")


def _phone_arguments(p: argparse.ArgumentParser) -> None:
    _json_option(p)
    actions = p.add_subparsers(dest="action")
    _json_option(actions.add_parser("show", help="Its address, and which phones may open it (default)"), within=True)
    on = actions.add_parser("on", help="Turn it on, for these phones")
    on.add_argument("devices", nargs="*", metavar="PHONE", help="MAC address, IP address or name")
    on.add_argument("--password-stdin", action="store_true", help="Read its password from stdin")
    _json_option(on, within=True)
    actions.add_parser("off", help="Turn it off")
    for name, does in (("add", "Let another phone open it"), ("remove", "Don't let a phone open it any more")):
        actions.add_parser(name, help=does).add_argument("client", metavar="PHONE")
    password = actions.add_parser("password", help="Give it a new password")
    password.add_argument("--password-stdin", action="store_true", help="Read it from stdin")
    _json_option(password, within=True)
    actions.add_parser("serve")  # what the watcher runs


def _no_password_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action")
    actions.add_parser("show", help="Who isn't asked (default)")
    for name, does in (("on", "Don't ask any more"), ("off", "Ask again")):
        c = actions.add_parser(name, help=does)
        c.add_argument("username", metavar="USER", nargs="?", help="whom (default: who runs this)")


def _vpn_arguments(p: argparse.ArgumentParser) -> None:
    _json_option(p)
    actions = p.add_subparsers(dest="action")
    # SUPPRESS: else the default here would undo `twinfi vpn --json list`
    actions.add_parser("list", help="Which devices go through which VPN (default)").add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Machine-readable output"
    )
    on = actions.add_parser("on", help="Send devices through a VPN: without it, they have no internet")
    on.add_argument("interface", nargs="?", help="the VPN's interface, such as wg0 (default: auto, the one that is up)")
    on.add_argument("--only", metavar="DEVICE", nargs="+", help="only these: a device's name, MAC or address")
    on.add_argument("--all", dest="all_devices", action="store_true", help="every device, guests too")
    actions.add_parser("off", help="Let devices use this computer's own connection again")
    for name, text in (
        ("add", "Send one more device through it"),
        ("remove", "Let a device past it"),
    ):
        actions.add_parser(name, help=text).add_argument("client", metavar="device", help="its name, MAC or address")
    add = actions.add_parser("import", help="Add a VPN from its OpenVPN (.ovpn) or WireGuard (.conf) file")
    add.add_argument("file", help="the file; - reads it from standard input")
    add.add_argument("--name", help="what to call it, up to 15 letters (default: from the file's name)")
    add.add_argument("--username", metavar="NAME", help="the name to sign in with, if the VPN asks for one")
    add.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from standard input; that of a locked key in the next line",
    )
    add.add_argument("--no-connect", action="store_true", help="only add it")
    connect = actions.add_parser(
        "connect", help="Connect a VPN added from a file, and keep it connected while the hotspot runs"
    )
    disconnect = actions.add_parser("disconnect", help="Disconnect it, until you connect it again")
    for each in (connect, disconnect):
        each.add_argument("vpn", nargs="?", help="its name (default: the only one)")
    for each in (connect, add):
        each.add_argument("--log", action="store_true", help="show what happens while it connects, and the VPN's log")
    actions.add_parser("delete", help="Delete a VPN added from a file").add_argument("vpn", help="its name")


def _why_slow_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("client", nargs="?", help="only what slows this device: its name, MAC or address")
    p.add_argument(
        "--speed",
        action="store_true",
        help="Measure the internet connection (downloads up to 50 MB from speed.cloudflare.com) and "
        "the Wi-Fi to the devices (up to 20 MB each)",
    )
    _json_option(p)


def _usage_arguments(p: argparse.ArgumentParser) -> None:
    formats = p.add_mutually_exclusive_group()
    _json_option(formats)
    formats.add_argument("--csv", action="store_true", help="Every day kept, for a spreadsheet")


def _start_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--method",
        default=None,
        choices=validate.METHODS,
        help="Method for this run (default: the profile's method setting, normally auto)",
    )
    p.add_argument(
        "--allow-disconnect",
        "--force",
        dest="allow_disconnect",
        action="store_true",
        help="Allow falling back to a mode that disconnects WiFi",
    )
    p.add_argument(
        "--wait-sta",
        metavar="SECONDS",
        type=float,
        default=0,
        help="Wait for WiFi to connect first, to share its channel",
    )
    p.add_argument("--interface", metavar="IFACE", help="WiFi interface to use (default: from config/auto)")


def _start_arguments(p: argparse.ArgumentParser) -> None:
    _start_options(p)
    p.add_argument("--ssid", help="Set the SSID of the active profile before starting")
    p.add_argument("--password-stdin", action="store_true", help="Read a new password from stdin before starting")
    _json_option(p)
    # The sleep hook's: start as the hotspot stopped by `stop --for-resume` was started.
    p.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)


def _stop_arguments(p: argparse.ArgumentParser) -> None:
    # The sleep hook's: remember how the hotspot was started, for `start --resume`.
    p.add_argument("--for-resume", action="store_true", help=argparse.SUPPRESS)


def _status_arguments(p: argparse.ArgumentParser) -> None:
    _json_option(p)
    p.add_argument("--clients", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--check", action="store_true", help="Exit 0 if the hotspot is running, 3 if not")
    p.add_argument(
        "--serve",
        action="store_true",
        help="For programs: answer each line of input with the status, as a line of JSON",
    )
    # Deprecated aliases kept for scripts written against apsta <= 0.6.
    p.add_argument("--disconnect", metavar="CLIENT", help=argparse.SUPPRESS)
    p.add_argument("--limit-client", metavar="CLIENT", help=argparse.SUPPRESS)
    p.add_argument("--limit-kbps", type=int, help=argparse.SUPPRESS)
    p.add_argument("--use-profile", metavar="NAME", help=argparse.SUPPRESS)


def _clients_arguments(p: argparse.ArgumentParser) -> None:
    _json_option(p)
    actions = p.add_subparsers(dest="action", metavar="ACTION")
    actions.add_parser("list", help="List connected clients")
    c = actions.add_parser("disconnect", help="Disconnect a client (MAC, IP or hostname)")
    c.add_argument("client")
    c.add_argument("--block", action="store_true", help="Also keep it out, until it is unblocked")
    actions.add_parser("unblock", help="Allow a blocked client again").add_argument("client")
    c = actions.add_parser("limit", help="Limit a client's bandwidth")
    c.add_argument("client")
    c.add_argument("kbps", type=int)
    actions.add_parser("unlimit", help="Remove a client's bandwidth limit").add_argument("client")
    c = actions.add_parser("cap", help="Give a client its own data cap, such as 500MB (off: no cap for it)")
    c.add_argument("client")
    c.add_argument("size")
    actions.add_parser("uncap", help="Give a client the profile's data_cap again").add_argument("client")
    c = actions.add_parser("guest", help="Let a client join for a while, such as 3h, then block it (off: call it off)")
    c.add_argument("client", nargs="?")
    c.add_argument("length", nargs="?")
    actions.add_parser("pause", help="Take the internet from a client until you resume it").add_argument("client")
    actions.add_parser("resume", help="Give a paused client its internet back").add_argument("client")
    c = actions.add_parser(
        "downtime", help="When a client has no internet, such as 21:00-07:00 (off: never; no client: list them)"
    )
    c.add_argument("client", nargs="?")
    c.add_argument("window", nargs="?", help="FROM-UNTIL times, such as 21:00-07:00; off: no downtime")
    c.add_argument("--days", help="the days it begins: daily (default), weekdays, or days such as mon-thu,sun")
    c = actions.add_parser("address", help="Give a client a fixed address (off: any address; no client: list them)")
    c.add_argument("client", nargs="?")
    c.add_argument("address", nargs="?", help="its last number, such as 50; without it, the address it has now")
    c = actions.add_parser(
        "forward", help="Lead a port of this computer to a client, such as 8080 80 (no client: list the ports)"
    )
    c.add_argument("client", nargs="?")
    c.add_argument("port", nargs="?")
    c.add_argument("to_port", metavar="client_port", nargs="?", help="the client's port, if it is another one")
    c.add_argument("--udp", action="store_true", help="UDP instead of TCP")
    c = actions.add_parser("unforward", help="Stop forwarding a port")
    c.add_argument("port")
    c.add_argument("--udp", action="store_true", help="UDP instead of TCP")
    c = actions.add_parser(
        "screentime", help="How long a client has internet each day, such as 2h (off: no limit; no client: list them)"
    )
    c.add_argument("client", nargs="?")
    c.add_argument("length", nargs="?")
    c = actions.add_parser("name", help="Name a client (no name: forget it; no client: list the names)")
    c.add_argument("client", nargs="?")
    c.add_argument("name", nargs="?")


def _config_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--set", dest="assignments", metavar="KEY=VALUE", action="append", help="Set a value (repeatable)")
    p.add_argument("--password-stdin", action="store_true", help="Read the new password from stdin/prompt")
    p.add_argument("--generate-password", action="store_true", help="Set a new random password")
    p.add_argument("--show-password", action="store_true", help="Show the password (root)")
    _json_option(p)


def _profile_arguments(p: argparse.ArgumentParser) -> None:
    actions = p.add_subparsers(dest="action", metavar="ACTION")
    actions.add_parser("list", help="List profiles")
    actions.add_parser("show", help="Show a profile").add_argument("name", nargs="?")
    actions.add_parser("use", help="Switch the active profile").add_argument("name")
    c = actions.add_parser("create", help="Create a profile")
    c.add_argument("name")
    c.add_argument("--from", dest="from_profile", help="Copy from this profile (default: active)")
    actions.add_parser("delete", help="Delete a profile").add_argument("name")


def _schedule_arguments(p: argparse.ArgumentParser) -> None:
    _json_option(p)
    p.add_argument(
        "window",
        nargs="?",
        help="ON-OFF times, such as 08:00-23:00; off: no schedule; apply: start or stop as it says now",
    )
    p.add_argument("--days", help="daily (default), weekdays, weekends, or days such as mon-fri or sat,sun")


def _backup_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("file", nargs="?", help="the file to make (default: twinfi-backup-DATE.json; -: print it)")


def _restore_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("file", nargs="?", help="a file twinfi backup made (-: read it from stdin)")
    p.add_argument("--undo", action="store_true", help="Put back the settings the last restore replaced")


def _report_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("file", nargs="?", help="the file to make (default: twinfi-report-DATE.txt; -: print it)")


def _uninstall_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--keep-config", action="store_true", help="Keep profiles and passwords in /etc/twinfi")
    p.add_argument("-y", "--yes", action="store_true", help="Don't ask for confirmation")


def _completion_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("shell", nargs="?", choices=validate.SHELLS)
    # Used by the generated scripts to complete profile names.
    p.add_argument("--profile-names", action="store_true", help=argparse.SUPPRESS)


COMMANDS: Tuple[Command, ...] = (
    Command(
        "detect", "Check what the WiFi hardware supports", "detect:cmd_detect", _json_option, ("iw",), changes=_never
    ),
    Command("start", "Start the hotspot", "hotspot:cmd_start", _start_arguments, ("iw", "ip"), changes=_never),
    Command("stop", "Stop the hotspot", "hotspot:cmd_stop", _stop_arguments, changes=_never),
    Command(
        "restart",
        "Stop the hotspot and start it again the same way",
        "hotspot:cmd_restart",
        tools=("iw", "ip"),
        changes=_always,
    ),
    Command(
        "run",
        "Start and supervise the hotspot in the foreground (used by the service)",
        "hotspot:cmd_run",
        _start_options,
        ("iw", "ip"),
        changes=_never,
    ),
    Command("status", "Show hotspot status", "status:cmd_status", _status_arguments, changes=_status_changes),
    Command(
        "clients",
        "List and manage hotspot clients",
        "clients:cmd_clients",
        _clients_arguments,
        changes=_clients_changes,
    ),
    Command(
        "sites",
        "Block sites and ads, for everyone or one device",
        "sites:cmd_sites",
        _sites_arguments,
        changes=_sites_changes,
    ),
    Command("groups", "Limits for several devices at once", "groups:cmd_groups", _groups_arguments, changes=_but()),
    Command(
        "people", "Give people passwords of their own", "people:cmd_people", _people_arguments, changes=_but("show")
    ),
    Command(
        "guest",
        "A second network for guests, apart from your devices",
        "guest:cmd_guest",
        _guest_arguments,
        changes=_but("show"),
    ),
    # Its settings are files of their own: turning it off must work when the others are lost.
    Command("phone", "Control the hotspot from your phone", "phone:cmd_phone", _phone_arguments, changes=_never),
    Command(
        "no-password",
        "Do everyday actions in the app without typing the password",
        "nopassword:cmd_no_password",
        _no_password_arguments,
        changes=_never,
    ),
    Command(
        "vpn",
        "Send devices through a VPN of this computer, or not at all",
        "vpn:cmd_vpn",
        _vpn_arguments,
        changes=_but("connect", "disconnect"),  # they change none of the hotspot's settings
    ),
    Command(
        "config",
        "View or change the active profile's settings",
        "config:cmd_config",
        _config_arguments,
        changes=_config_changes,
    ),
    Command("qr", "Show a QR code phones can scan to join (root)", "qr:cmd_qr", changes=_never),
    Command(
        "profile", "Manage named hotspot profiles", "profile:cmd_profile", _profile_arguments, changes=_but("show")
    ),
    Command("enable", "Start the hotspot at boot (systemd, OpenRC, runit)", "service:cmd_enable", changes=_never),
    Command("disable", "Stop starting the hotspot at boot", "service:cmd_disable", changes=_never),
    Command(
        "schedule",
        "Start and stop the hotspot at set times (systemd)",
        "schedule:cmd_schedule",
        _schedule_arguments,
        changes=_never,
    ),
    Command(
        "backup",
        "Save every setting, with the passwords (root)",
        "backup:cmd_backup",
        _backup_arguments,
        changes=_never,
    ),
    Command(
        "restore",
        "Put the settings of a backup in place (root)",
        "backup:cmd_restore",
        _restore_arguments,
        changes=_never,
    ),
    Command("usage", "Show what each device used, day by day", "usage:cmd_usage", _usage_arguments, changes=_never),
    Command(
        "why-slow", "Find what slows the hotspot", "slow:cmd_why_slow", _why_slow_arguments, ("iw",), changes=_never
    ),
    Command(
        "report",
        "Save what an issue about a problem needs, names left out (root)",
        "report:cmd_report",
        _report_arguments,
        changes=_never,
    ),
    Command("scan-usb", "Detect USB WiFi adapters", "usb:cmd_scan_usb", changes=_never),
    Command("recommend", "Suggest a USB adapter to buy", "usb:cmd_recommend", tools=("iw",), changes=_never),
    Command(
        "update",
        "Update twinfi to the latest release (root)",
        "install:cmd_update",
        aliases=("upgrade",),
        changes=_never,
    ),
    Command(
        "uninstall",
        "Remove twinfi, its settings and its log (root)",
        "install:cmd_uninstall",
        _uninstall_arguments,
        changes=_never,
    ),
    Command(
        "completion",
        "Print a shell completion script",
        "completion:cmd_completion",
        _completion_arguments,
        changes=_never,
    ),
)
BY_NAME: Dict[str, Command] = {name: c for c in COMMANDS for name in (c.name, *c.aliases)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twinfi",
        description="Run a WiFi hotspot while staying connected to WiFi.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EPILOG,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    for command in COMMANDS:
        subparser = sub.add_parser(command.name, help=command.help, aliases=list(command.aliases))
        if command.arguments is not None:
            command.arguments(subparser)
    return parser


def load_handler(command: Command) -> Handler:
    """Import the function that runs ``command``."""
    module, _, function = command.handler.partition(":")
    found: object = getattr(importlib.import_module(f"{__package__}.{module}"), function)
    if not callable(found):
        raise TypeError(f"{command.handler} is not a function")

    def handler(args: Args) -> int:
        code = found(args)
        return code if isinstance(code, int) else 0

    return handler
