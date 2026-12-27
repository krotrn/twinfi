"""update / uninstall: twinfi updating and removing itself, the way it was installed.

Everything is imported up front: `uninstall` deletes twinfi's own files
part-way through, after which nothing more can be imported.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import __version__
from ..core import log, output, paths, shell
from ..core.errors import TwinfiError, UsageError
from ..services import guard, hotspot, installation, nopassword, schedule, vpnfiles
from ..services.installation import Installation, Release
from .args import Args
from .service import boot_service_present, disable_boot_service, twinfi_binary

HOW = {
    "pacman": "from the twinfi pacman repository",
    "deb": "from the .deb package",
    "rpm": "from the .rpm package",
    "nix": "with Nix",
    "source": "with install.sh",
    "checkout": "from a git checkout",
    "pip": "with pip",
}
PIP_HINTS = {
    "update": ["sudo pipx upgrade --global twinfi", "or: pip install --upgrade twinfi"],
    "uninstall": ["sudo pipx uninstall --global twinfi", "or: pip uninstall twinfi"],
}
NIX_HINTS = {
    "update": [
        "NixOS: nix flake update twinfi, then: sudo nixos-rebuild switch",
        "or, in a profile: nix profile upgrade twinfi",
    ],
    "uninstall": [
        "NixOS: take programs.twinfi out of the configuration, then: sudo nixos-rebuild switch",
        "or, in a profile: nix profile remove twinfi",
    ],
}
# zypper's exit codes for "done, but": reboot or restart needed, a repository skipped, a scriptlet failed.
ZYPPER_DONE = (0, 102, 103, 106, 107)


def _run(argv: List[str], what: str, env: Optional[Dict[str, str]] = None) -> None:
    shell.run_visible(argv, env=env).check(what)


def _zypper(argv: List[str], what: str) -> None:
    result = shell.run_visible(["zypper", "--non-interactive", *argv])
    if result.returncode not in ZYPPER_DONE:
        result.check(what)


# ── update ────────────────────────────────────────────────────────────────────


def _update_pacman(inst: Installation, release: Release, tmp: Path) -> None:
    _run(["pacman", "-Sy", "--needed", "--noconfirm", "twinfi"], "Updating the package")


def _update_deb(inst: Installation, release: Release, tmp: Path) -> None:
    if installation.uses_ppa():
        _run(["apt-get", "update"], "Refreshing the package lists")
        _run(["apt-get", "install", "-y", "--only-upgrade", "twinfi"], "Updating the package")
        return
    name = release.asset("_all.deb")
    if name is None:
        raise TwinfiError(f"twinfi {release.version} has no .deb package.")
    output.info(f"Downloading {name}")
    deb = installation.download_asset(release, name, tmp)
    _run(["apt-get", "install", "-y", str(deb)], "Installing the package")


def _update_rpm(inst: Installation, release: Release, tmp: Path) -> None:
    if installation.from_copr():
        _run(["dnf", "upgrade", "--refresh", "-y", "twinfi"], "Updating the package")
        return
    name = release.asset(".noarch.rpm")
    if name is None:
        raise TwinfiError(f"twinfi {release.version} has no .rpm package.")
    output.info(f"Downloading {name}")
    rpm = installation.download_asset(release, name, tmp)
    if shell.have("dnf"):
        _run(["dnf", "install", "-y", str(rpm)], "Updating the package")
    else:  # openSUSE. The package has no signature; its checksum was checked.
        _zypper(["install", "--allow-unsigned-rpm", str(rpm)], "Updating the package")


def _update_source(inst: Installation, release: Release, tmp: Path) -> None:
    output.info(f"Downloading the twinfi {release.version} source")
    tree = installation.fetch_source(release.version, tmp)
    _run(["bash", str(tree / "install.sh")], "Running install.sh", env={"PREFIX": str(inst.prefix)})


UPDATE: Dict[str, Callable[[Installation, Release, Path], None]] = {
    "pacman": _update_pacman,
    "deb": _update_deb,
    "rpm": _update_rpm,
    "source": _update_source,
}


def _installed_version() -> str:
    words = shell.out([twinfi_binary(), "--version"]).split()
    return words[-1] if words else ""


def cmd_update(args: Args) -> int:
    inst = installation.detect()
    if inst.method == "checkout":
        raise TwinfiError("twinfi runs from a git checkout; update it with git.", hints=[f"git -C {inst.root} pull"])
    if inst.method == "pip":
        raise TwinfiError("twinfi was installed with pip; update it the same way.", hints=PIP_HINTS["update"])
    if inst.method == "nix":
        raise TwinfiError("twinfi was installed with Nix; update it the same way.", hints=NIX_HINTS["update"])
    hotspot.require_root("Updating twinfi")
    output.head("twinfi — Update")
    release = installation.latest_release()
    if not installation.is_newer(release.version, __version__):
        output.ok(f"twinfi {__version__} is the latest version.")
        output.blank()
        return 0
    output.info(f"Updating twinfi {__version__} → {release.version} (installed {HOW[inst.method]})")
    output.blank()
    running = hotspot.current() is not None
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp).chmod(0o755)  # apt reads a downloaded .deb as its own user
        UPDATE[inst.method](inst, release, Path(tmp))
    output.blank()
    now = _installed_version()
    if now and installation.is_newer(release.version, now):
        output.warn(f"Your package source still has twinfi {now}; {release.version} should reach it soon.")
    else:
        output.ok(f"twinfi {release.version} installed.")
    if hotspot.current():
        output.info("The running hotspot uses the new version after a restart: sudo twinfi restart")
    elif running and inst.method != "source":  # the packages do that; install.sh leaves it running
        output.info("The hotspot was stopped for the update; it starts again by itself.")
    elif running:
        output.info("The hotspot was stopped for the update. Start it again: sudo twinfi start")
    output.blank()
    return 0


# ── uninstall ─────────────────────────────────────────────────────────────────


def _remove_pacman(inst: Installation, tmp: Path) -> None:
    _run(["pacman", "-Rns", "--noconfirm", "twinfi"], "Removing the package")
    if installation.remove_pacman_repo():
        output.ok(f"Removed the twinfi repository from {paths.PACMAN_CONF}")


def _remove_deb(inst: Installation, tmp: Path) -> None:
    ppa = installation.uses_ppa()
    _run(["apt-get", "purge", "-y", "twinfi"], "Removing the package")
    drop_ppa = ppa and shell.have("add-apt-repository")
    if drop_ppa and shell.run_visible(["add-apt-repository", "--remove", "-y", installation.PPA]).ok:
        output.ok(f"Removed {installation.PPA}")


def _remove_rpm(inst: Installation, tmp: Path) -> None:
    # Only twinfi: dnf would take what it needed along too, such as systemd-udev.
    if shell.have("dnf"):
        _run(["dnf", "remove", "-y", "--setopt=clean_requirements_on_remove=False", "twinfi"], "Removing the package")
    else:
        _zypper(["remove", "--no-clean-deps", "twinfi"], "Removing the package")


def _remove_source(inst: Installation, tmp: Path) -> None:
    script = installation.install_script(inst, __version__, tmp)
    _run(["bash", str(script), "--uninstall"], "Running install.sh --uninstall", env={"PREFIX": str(inst.prefix)})


def _remove_pip(inst: Installation, tmp: Path) -> None:
    output.warn("twinfi was installed with pip; remove the Python package the same way:")
    for hint in PIP_HINTS["uninstall"]:
        output.hint(hint)


def _remove_nix(inst: Installation, tmp: Path) -> None:
    output.warn("twinfi was installed with Nix; remove the package the same way:")
    for hint in NIX_HINTS["uninstall"]:
        output.hint(hint)


def _remove_checkout(inst: Installation, tmp: Path) -> None:
    output.info(f"twinfi runs from the git checkout in {inst.root}; delete it yourself when you no longer need it.")


REMOVE: Dict[str, Callable[[Installation, Path], None]] = {
    "pacman": _remove_pacman,
    "deb": _remove_deb,
    "rpm": _remove_rpm,
    "nix": _remove_nix,
    "source": _remove_source,
    "checkout": _remove_checkout,
    "pip": _remove_pip,
}


def _confirm(what: str) -> bool:
    if not sys.stdin.isatty():
        raise UsageError("Nothing removed: confirm with --yes when not running in a terminal.")
    return input(f"Remove {what}? [y/N] ").strip().lower() in ("y", "yes")


def cmd_uninstall(args: Args) -> int:
    hotspot.require_root("Uninstalling twinfi")
    inst = installation.detect()
    output.head("twinfi — Uninstall")
    what = "twinfi, its boot service and schedule, its log"
    if not args.keep_config:
        what += f", its settings and passwords ({paths.CONFIG_DIR}) and its usage history ({paths.DATA_DIR})"
    output.info(f"twinfi {__version__}, installed {HOW[inst.method]}")
    if not args.yes and not _confirm(what):
        output.info("Nothing removed.")
        return 1
    output.blank()

    nopassword.remove()  # the rule would wait for the next install
    if schedule.remove():  # first, so its timer can't start the hotspot again
        output.ok("Removed the hotspot's schedule.")
    hotspot.request_stop()  # twinfi.service's watcher must not restart it meanwhile
    guard.stop()  # first, so it can't restart what is being stopped
    st = hotspot.stop()
    if st:
        output.ok(f"Hotspot '{st.ssid}' stopped.")
    if boot_service_present():
        disable_boot_service()

    if not args.keep_config:
        for name in vpnfiles.delete_all():
            output.ok(f"Deleted the VPN {name}")
    with tempfile.TemporaryDirectory() as tmp:
        REMOVE[inst.method](inst, Path(tmp))
    log.stop()  # its messages would recreate the log being removed
    for path in installation.remove_leftovers(args.keep_config):
        output.ok(f"Removed {path}")

    output.blank()
    if args.keep_config:
        output.ok(
            f"twinfi removed. Your settings are still in {paths.CONFIG_DIR}, the usage history in {paths.DATA_DIR}."
        )
    else:
        output.ok("twinfi removed completely.")
    output.blank()
    return 0
