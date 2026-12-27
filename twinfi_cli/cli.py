"""Command-line interface: parsing, dispatch and error rendering.

This is the only module that turns :class:`TwinfiError` into an exit code.
The commands themselves are declared in :mod:`twinfi_cli.cmd.registry`.
"""

from __future__ import annotations

import os
import sys
from typing import List, Optional

from .cmd.args import from_namespace
from .cmd.registry import BY_NAME, Command, build_parser, load_handler
from .config.everyday import is_everyday
from .core import output, shell
from .core.errors import TwinfiError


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
    with output.machine_output(args.json or (args.command == "backup" and args.file == "-")):
        try:
            if os.geteuid() == 0:
                from . import legacy

                legacy.migrate()
            command = BY_NAME[args.command]
            _check_tools(command)
            if command.changes(args):
                from .services import lifecycle  # `twinfi status` does without

                lifecycle.require_settings()  # before anything is written: not half of it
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


def everyday(argv: List[str]) -> int:
    """The twinfi-everyday command: what polkit may let a user run as root without a password."""
    if not is_everyday(argv):
        print(f"twinfi {' '.join(argv)}: this needs the password; use twinfi.", file=sys.stderr)
        return 1
    return main(argv)


def run_everyday() -> None:
    sys.exit(everyday(sys.argv[1:]))


def run_legacy() -> None:
    """The `apsta` command: twinfi under its name before 0.13."""
    print("apsta is now called twinfi; please use 'twinfi' (the old name will go away).", file=sys.stderr)
    sys.exit(main())
