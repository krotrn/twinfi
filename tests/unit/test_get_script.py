"""get.sh, the one-command installer: which route it takes on each distribution."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List

GET = Path(__file__).resolve().parents[2] / "get.sh"
if not GET.exists():
    # Distribution package builds (e.g. Debian's pybuild) copy only the package and tests.
    raise unittest.SkipTest("get.sh is not part of this tree")


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class GetScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        # The expected commands are a regular user's (with sudo), so run as one even under root.
        bin_dir = tempfile.TemporaryDirectory()
        self.addCleanup(bin_dir.cleanup)
        fake_id = Path(bin_dir.name) / "id"
        fake_id.write_text("#!/bin/sh\necho 1000\n")  # get.sh only asks `id -u`
        fake_id.chmod(0o755)
        self.path = f"{bin_dir.name}{os.pathsep}{os.environ.get('PATH', '')}"

    def dry_run(self, os_release: str, *args: str, display: bool = False) -> List[str]:
        with tempfile.NamedTemporaryFile("w", suffix="os-release") as f:
            f.write(os_release)
            f.flush()
            env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
            env["TWINFI_OS_RELEASE"] = f.name
            env["PATH"] = self.path
            if display:
                env["WAYLAND_DISPLAY"] = "wayland-0"
            result = subprocess.run(
                ["sh", str(GET), "--dry-run", *args], env=env, capture_output=True, text=True, check=False
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line[2:] for line in result.stdout.splitlines() if line.startswith("+ ")]

    def test_arch_uses_the_pacman_repository(self) -> None:
        commands = self.dry_run("ID=endeavouros\nID_LIKE=arch\n")
        self.assertEqual(commands[-1], "sudo pacman -Sy --needed --noconfirm twinfi hostapd dnsmasq")

    def test_ubuntu_derivatives_use_the_ppa(self) -> None:
        commands = self.dry_run('ID=linuxmint\nID_LIKE="ubuntu debian"\n')
        self.assertIn("sudo add-apt-repository -y ppa:krotrn/apsta", commands)
        self.assertEqual(commands[-1], "sudo apt-get install -y twinfi")

    def test_debian_uses_the_release_deb(self) -> None:
        commands = self.dry_run("ID=debian\n")
        self.assertIn("download and verify twinfi_VERSION-1_all.deb", commands)

    def test_fedora_uses_the_release_rpm(self) -> None:
        commands = self.dry_run("ID=fedora\n")
        self.assertIn("download and verify twinfi-VERSION-1.noarch.rpm", commands)
        self.assertRegex(commands[-2], r"dnf install -y --setopt=install_weak_deps=False \S+\.rpm$")
        # On their own: one that is missing must not keep twinfi from being installed.
        self.assertEqual(commands[-1], "sudo dnf install -y hostapd dnsmasq python3-jeepney nftables")
        self.assertNotIn("gtk4", commands[-1])
        self.assertIn("gtk4", self.dry_run("ID=fedora\n", "--gui")[-1])

    def test_opensuse_uses_the_release_rpm(self) -> None:
        tumbleweed = 'ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\n'
        commands = self.dry_run(tumbleweed)
        self.assertIn("download and verify twinfi-VERSION-1.noarch.rpm", commands)
        self.assertRegex(
            commands[-2], r"zypper --non-interactive install --no-recommends --allow-unsigned-rpm \S+\.rpm$"
        )
        self.assertEqual(commands[-1], "sudo zypper --non-interactive install hostapd dnsmasq python3-jeepney nftables")

    def test_optional_packages_and_the_apps_are_installed_apart(self) -> None:
        """zypper installs nothing at all when it doesn't know one of the names."""
        for system, app in (("ID=opensuse-tumbleweed\n", "typelib-1_0-Adw-1"), ("ID=fedora\n", "libadwaita")):
            commands = self.dry_run(system, "--gui")
            self.assertRegex(commands[-2], r" install( -y)? hostapd dnsmasq python3-jeepney nftables$")
            self.assertIn(app, commands[-1])
            self.assertNotIn("hostapd", commands[-1])

    def test_other_distributions_install_from_source_with_their_dependencies(self) -> None:
        commands = self.dry_run("ID=alpine\n")
        self.assertEqual(commands[0], "sudo apk add bash python3 networkmanager iw iproute2")
        self.assertEqual(commands[-1], "sudo bash twinfi-VERSION/install.sh")

    def test_nixos_is_pointed_to_the_flake(self) -> None:
        """Nothing outside its configuration stays installed there."""
        with tempfile.NamedTemporaryFile("w", suffix="os-release") as f:
            f.write("ID=nixos\n")
            f.flush()
            result = subprocess.run(
                ["sh", str(GET), "--dry-run"],
                env={**os.environ, "TWINFI_OS_RELEASE": f.name},
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("nix run github:krotrn/twinfi", result.stderr)
        self.assertNotIn("install.sh", result.stdout)

    def zypper_exits(self, code: int) -> "subprocess.CompletedProcess[str]":
        """What get.sh's as_root makes of zypper's exit ``code``."""
        functions = GET.read_text(encoding="utf-8").replace('\nmain "$@"\n', "\n")
        script = f"{functions}\nset +e\nzypper() {{ return {code}; }}\nas_root zypper install x\n"
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)

    def test_zypper_reports_more_than_failure(self) -> None:
        for code in (0, 102, 103, 106, 107):  # installed, and there is something to tell, such as a broken repository
            self.assertEqual(self.zypper_exits(code).returncode, 0, code)
        for code in (4, 8, 104):  # 104: no such package, so none was installed
            self.assertNotEqual(self.zypper_exits(code).returncode, 0, code)

    def test_source_flag_skips_packages(self) -> None:
        commands = self.dry_run("ID=arch\n", "--source")
        self.assertEqual(commands[0], "sudo pacman -Sy --needed --noconfirm python networkmanager iw iproute2")
        self.assertNotIn("twinfi", commands[0].split())
        self.assertEqual(commands[-1], "sudo bash twinfi-VERSION/install.sh")

    def test_desktop_libraries_follow_the_session(self) -> None:
        self.assertNotIn("gtk4", " ".join(self.dry_run("ID=arch\n")))
        self.assertIn("gtk4", " ".join(self.dry_run("ID=arch\n", display=True)))
        self.assertNotIn("gtk4", " ".join(self.dry_run("ID=arch\n", "--cli-only", display=True)))
        self.assertIn("gtk4", " ".join(self.dry_run("ID=arch\n", "--gui")))

    def test_unknown_option_fails(self) -> None:
        result = subprocess.run(["sh", str(GET), "--bogus"], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Unknown option", result.stderr)
