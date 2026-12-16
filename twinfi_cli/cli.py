"""Command-line interface: argument parsing, dispatch and error rendering.

This is the only module that turns :class:`TwinfiError` into an exit code.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__
from .cmd.args import Args, from_namespace
from .cmd.completion import GENERATORS
from .config import validate
from .core import output, shell
from .core.errors import TwinfiError

EPILOG = """
examples:
  twinfi detect                         what your WiFi card can do
  sudo twinfi start                     start (keeps WiFi when the card allows it)
  sudo twinfi start --allow-disconnect  also allow modes that drop WiFi
  sudo twinfi stop
  twinfi status | twinfi clients
  sudo twinfi config --set ssid=MyHotspot
  sudo twinfi config --password-stdin
  sudo twinfi enable                    start at boot, recover after sleep
  sudo twinfi update                    update to the latest release
  sudo twinfi uninstall                 remove twinfi and its settings
"""


Handler = Callable[[Args], int]


def _no_arguments(parser: argparse.ArgumentParser) -> None:
    pass


@dataclass(frozen=True)
class Command:
    """One ``twinfi COMMAND``: everything about it is declared here, in :data:`COMMANDS`."""

    name: str
    help: str
    # "module:function" in twinfi_cli.cmd, imported only when the command runs,
    # so `twinfi status` (which the app runs every few seconds) loads only its own code.
    handler: str
    arguments: Callable[[argparse.ArgumentParser], None] = _no_arguments
    tools: Tuple[str, ...] = ()  # needed to work at all, checked up front for a clear message
    aliases: Tuple[str, ...] = ()


def _json_option(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="Machine-readable output")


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
    c.add_argument("--block", action="store_true", help="Also stop it reconnecting (hostapd mode)")
    actions.add_parser("unblock", help="Allow a blocked client again").add_argument("client")
    c = actions.add_parser("limit", help="Limit a client's bandwidth")
    c.add_argument("client")
    c.add_argument("kbps", type=int)
    actions.add_parser("unlimit", help="Remove a client's bandwidth limit").add_argument("client")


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


def _uninstall_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--keep-config", action="store_true", help="Keep profiles and passwords in /etc/twinfi")
    p.add_argument("-y", "--yes", action="store_true", help="Don't ask for confirmation")


def _completion_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("shell", nargs="?", choices=tuple(GENERATORS))
    # Used by the generated scripts to complete profile names.
    p.add_argument("--profile-names", action="store_true", help=argparse.SUPPRESS)


COMMANDS: Tuple[Command, ...] = (
    Command("detect", "Check what the WiFi hardware supports", "detect:cmd_detect", _json_option, ("iw",)),
    Command("start", "Start the hotspot", "hotspot:cmd_start", _start_arguments, ("iw", "ip")),
    Command("stop", "Stop the hotspot", "hotspot:cmd_stop", _stop_arguments),
    Command(
        "run",
        "Start and supervise the hotspot in the foreground (used by the service)",
        "hotspot:cmd_run",
        _start_options,
        ("iw", "ip"),
    ),
    Command("status", "Show hotspot status", "status:cmd_status", _status_arguments),
    Command("clients", "List and manage hotspot clients", "clients:cmd_clients", _clients_arguments),
    Command("config", "View or change the active profile's settings", "config:cmd_config", _config_arguments),
    Command("qr", "Show a QR code phones can scan to join (root)", "qr:cmd_qr"),
    Command("profile", "Manage named hotspot profiles", "profile:cmd_profile", _profile_arguments),
    Command("enable", "Start the hotspot at boot (systemd, OpenRC, runit)", "service:cmd_enable"),
    Command("disable", "Stop starting the hotspot at boot", "service:cmd_disable"),
    Command("scan-usb", "Detect USB WiFi adapters", "usb:cmd_scan_usb"),
    Command("recommend", "Suggest a USB adapter to buy", "usb:cmd_recommend", tools=("iw",)),
    Command("update", "Update twinfi to the latest release (root)", "install:cmd_update", aliases=("upgrade",)),
    Command(
        "uninstall", "Remove twinfi, its settings and its log (root)", "install:cmd_uninstall", _uninstall_arguments
    ),
    Command("completion", "Print a shell completion script", "completion:cmd_completion", _completion_arguments),
)
_BY_NAME: Dict[str, Command] = {name: c for c in COMMANDS for name in (c.name, *c.aliases)}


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
        command.arguments(sub.add_parser(command.name, help=command.help, aliases=list(command.aliases)))
    return parser


def load_handler(command: Command) -> Handler:
    """Import the function that runs ``command``."""
    module, _, function = command.handler.partition(":")
    found: object = getattr(importlib.import_module(f"{__package__}.cmd.{module}"), function)
    if not callable(found):
        raise TypeError(f"{command.handler} is not a function")

    def handler(args: Args) -> int:
        code = found(args)
        return code if isinstance(code, int) else 0

    return handler


def _check_tools(command: Command) -> None:
    missing = [t for t in command.tools if not shell.have(t)]
    if missing:
        raise TwinfiError(
            f"Missing required tools: {', '.join(missing)}",
            hints=["Install the iw and iproute2 packages."],
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = from_namespace(parser.parse_args(argv))
    if not args.command:
        parser.print_help()
        return 0
    output.show_library_messages()
    with output.machine_output(args.json):
        try:
            if os.geteuid() == 0:
                from . import legacy

                legacy.migrate()
            command = _BY_NAME[args.command]
            _check_tools(command)
            return load_handler(command)(args)
        except TwinfiError as exc:
            output.err(exc.message)
            for hint in exc.hints:
                output.hint(hint)
            return exc.exit_code
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)
            return 130


def run() -> None:
    """Console-script entry point."""
    sys.exit(main())


def run_legacy() -> None:
    """The `apsta` command: twinfi under its name before 0.13."""
    print("apsta is now called twinfi; please use 'twinfi' (the old name will go away).", file=sys.stderr)
    sys.exit(main())
