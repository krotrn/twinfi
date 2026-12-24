#!/usr/bin/env python3
"""Bump twinfi version across project metadata files."""

import re
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

TARGETS = [
    (Path("pyproject.toml"), r'^(version\s*=\s*")([^"]+)(")', re.MULTILINE),
    (Path("twinfi_cli/__init__.py"), r'(__version__\s*=\s*")([^"]+)(")', 0),
    (Path("packaging/arch/PKGBUILD"), r"^(pkgver=)([^\n]+)()", re.MULTILINE),
    (Path("packaging/rpm/twinfi.spec"), r"^(Version: +)(\S+)()", re.MULTILINE),
    # uv rewrites this on every `uv sync`; bumping it here keeps the release commit complete.
    (Path("uv.lock"), r'^(name = "twinfi"\nversion = ")([^"]+)(")', re.MULTILINE),
]

CHANGELOG = Path("debian/changelog")
PROJECT_CHANGELOG = Path("CHANGELOG.md")
METAINFO = Path("twinfi_gui/data/com.github.twinfi.Gtk.metainfo.xml")


def add_metainfo_release(new_version: str) -> None:
    """Add ``<release version="X.Y.Z" date="DATE"/>`` at the top of the AppStream releases."""
    text = METAINFO.read_text(encoding="utf-8")
    if f'<release version="{new_version}"' in text:
        return  # already listed
    if "<releases>\n" not in text:
        raise ValueError(f"{METAINFO} has no <releases> element")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    METAINFO.write_text(
        text.replace("<releases>\n", f'<releases>\n    <release version="{new_version}" date="{today}"/>\n', 1),
        encoding="utf-8",
    )


def release_project_changelog(new_version: str) -> None:
    """Turn ``## [Unreleased]`` into ``## [X.Y.Z] - DATE`` and open a fresh Unreleased section."""
    text = PROJECT_CHANGELOG.read_text(encoding="utf-8")
    if re.search(rf"^## \[{re.escape(new_version)}\]", text, re.MULTILINE):
        return  # already released
    if "## [Unreleased]" not in text:
        raise ValueError(f"{PROJECT_CHANGELOG} has no '## [Unreleased]' section to release")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    PROJECT_CHANGELOG.write_text(
        text.replace("## [Unreleased]", f"## [Unreleased]\n\n## [{new_version}] - {today}", 1),
        encoding="utf-8",
    )


def bump_debian_changelog(new_version: str) -> None:
    """Prepend a `<new_version>-1` entry, reusing the top entry's series and maintainer."""
    text = CHANGELOG.read_text(encoding="utf-8")
    head = re.match(r"^(\S+) \(([^)]+)\) ([^;]+);", text)
    maintainer = re.search(r"^ -- (.+?)  ", text, re.MULTILINE)
    if not head or not maintainer:
        raise ValueError(f"Could not parse {CHANGELOG}")
    _, current, series = head.groups()
    # From debian/control, not the top entry: entries before 0.13 say apsta.
    source = re.search(r"^Source: (\S+)", Path("debian/control").read_text(encoding="utf-8"), re.MULTILINE)
    if not source:
        raise ValueError("Could not parse debian/control")
    package = source.group(1)
    if current.rsplit("-", 1)[0] == new_version:
        return  # already has an entry for this version
    stamp = format_datetime(datetime.now(timezone.utc))
    entry = (
        f"{package} ({new_version}-1) {series}; urgency=medium\n\n"
        f"  * Release {new_version}\n\n"
        f" -- {maintainer.group(1)}  {stamp}\n\n"
    )
    CHANGELOG.write_text(entry + text, encoding="utf-8")


def bump_version(new_version: str) -> int:
    if not re.match(r"^\d+\.\d+\.\d+(?:[-a-zA-Z0-9\.]+)?$", new_version):
        print(f"Invalid version: {new_version}")
        return 2

    for path, pattern, flags in TARGETS:
        content = path.read_text(encoding="utf-8")
        updated, count = re.subn(pattern, rf"\g<1>{new_version}\g<3>", content, count=1, flags=flags)
        if count != 1:
            print(f"Could not update version in {path}")
            return 3
        path.write_text(updated, encoding="utf-8")

    bump_debian_changelog(new_version)
    release_project_changelog(new_version)
    add_metainfo_release(new_version)
    print(f"Updated version to {new_version}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: scripts/bump_version.py <new-version>")
        raise SystemExit(1)
    raise SystemExit(bump_version(sys.argv[1]))
