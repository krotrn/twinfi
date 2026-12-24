"""report: a file about a problem, to attach to an issue."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ..core import output
from ..services import hotspot, report
from ..services.installation import REPO
from .args import Args
from .files import private_file

NEW_ISSUE = f"https://github.com/{REPO}/issues/new?template=bug_report.yml"


def cmd_report(args: Args) -> int:
    hotspot.require_root("Reading the logs")
    text = report.make()
    if args.file == "-":
        print(text, end="")
        return 0
    path = Path(args.file or f"twinfi-report-{datetime.now():%Y-%m-%d-%H%M%S}.txt")
    private_file(path, text)
    output.ok(f"Saved the report to {path}")
    output.warn("Passwords and names are taken out as well as twinfi can. Read it before you share it.")
    output.info(f"Then say what went wrong, and attach it: {NEW_ISSUE}")
    return 0
