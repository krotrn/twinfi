import hashlib
import io
import tarfile
import tempfile
import threading
import unittest
import unittest.mock as mock
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple

from tests.support import FakeShell, as_root, isolate_paths, make_state
from twinfi_cli import __version__, cli
from twinfi_cli.config import window
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.services import installation, schedule
from twinfi_cli.services.installation import Installation, Release

NEWER = "99.0.0"
SUMS = f"""\
{"d" * 64}  apsta-{NEWER}.tar.gz
{"a" * 64}  twinfi-{NEWER}-1-any.pkg.tar.zst
{"b" * 64}  twinfi-{NEWER}.tar.gz
{"e" * 64}  twinfi-{NEWER}-1.noarch.rpm
{"c" * 64}  twinfi_{NEWER}-1_all.deb
"""


def run_cli(*argv: str) -> Tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sh = FakeShell(tools=["dpkg", "pacman", "rpm"]).install(self)
        self.sh.on("dpkg", rc=1).on("pacman", rc=1).on("rpm", rc=1)

    def test_install_sh_lives_in_prefix_lib_twinfi(self) -> None:
        inst = installation.detect(Path("/opt/x/lib/twinfi"))
        self.assertEqual((inst.method, inst.prefix), ("source", Path("/opt/x")))

    def test_package_managers_are_asked_who_owns_the_module(self) -> None:
        self.sh.on("dpkg", "-S", rc=0)
        self.assertEqual(installation.detect(Path("/usr/lib/python3/dist-packages")).method, "deb")
        self.assertTrue(self.sh.called("dpkg", "-S", "/usr/lib/python3/dist-packages/twinfi_cli/__init__.py"))
        self.sh.on("dpkg", "-S", rc=1).on("pacman", "-Qo", rc=0)
        self.assertEqual(installation.detect(Path("/usr/lib/python3.14/site-packages")).method, "pacman")
        self.sh.on("pacman", "-Qo", rc=1).on("rpm", "-qf", rc=0)
        self.assertEqual(installation.detect(Path("/usr/share/twinfi")).method, "rpm")
        self.assertTrue(self.sh.called("rpm", "-qf", "/usr/share/twinfi/twinfi_cli/__init__.py"))

    def test_nix(self) -> None:
        root = Path("/nix/store/0abc-twinfi-0.15.0/lib/python3.13/site-packages")
        self.assertEqual(installation.detect(root).method, "nix")

    def test_git_checkout_and_pip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".git").mkdir()
            self.assertEqual(installation.detect(Path(tmp)).method, "checkout")
        self.assertEqual(installation.detect(Path("/home/u/.local/lib/python3.12/site-packages")).method, "pip")


class ReleaseTests(unittest.TestCase):
    def test_latest_release_reads_sha256sums(self) -> None:
        with mock.patch.object(installation, "_download", return_value=SUMS.encode()):
            release = installation.latest_release()
        self.assertEqual(release.version, NEWER)
        self.assertEqual(release.asset("_all.deb"), f"twinfi_{NEWER}-1_all.deb")

    def test_versions_compare_numerically(self) -> None:
        self.assertTrue(installation.is_newer("0.12.0", "0.11.10"))
        self.assertTrue(installation.is_newer("0.11.10", "0.11.9"))
        self.assertFalse(installation.is_newer("0.11.1", "0.11.1"))

    def test_download_asset_checks_the_sum(self) -> None:
        data = b"package"
        release = Release("1.0", {"a.deb": hashlib.sha256(data).hexdigest(), "b.deb": "0" * 64})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(installation, "_download", return_value=data):
            self.assertEqual(installation.download_asset(release, "a.deb", Path(tmp)).read_bytes(), data)
            with self.assertRaises(SetupError):
                installation.download_asset(release, "b.deb", Path(tmp))

    def test_fetch_source_extracts_the_tag(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("twinfi-1.0/install.sh")
            info.size = 3
            tar.addfile(info, io.BytesIO(b"#!\n"))
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(installation, "_download", return_value=buf.getvalue()),
        ):
            tree = installation.fetch_source("1.0", Path(tmp))
            self.assertTrue((tree / "install.sh").is_file())

    def test_download_failure_is_a_setup_error(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no network")), self.assertRaises(SetupError):
            installation.latest_release()

    def test_a_release_without_a_source_archive_has_no_version(self) -> None:
        sums = f"{'a' * 64}  apsta-1.0.tar.gz\n<html>an error page of three words</html>\n"
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(sums.encode())):
            with self.assertRaisesRegex(SetupError, "Could not tell the latest release's version"):
                installation.latest_release()

    def fetch(self, *members: tarfile.TarInfo) -> List[str]:
        """What ``fetch_source`` leaves in its directory, given an archive of (empty) ``members``."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for member in members:
                tar.addfile(member, io.BytesIO())
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            try:
                with mock.patch.object(installation, "_download", return_value=buf.getvalue()):
                    installation.fetch_source("1.0", dest)
            finally:
                self.assertEqual([p.name for p in Path(tmp).iterdir()], ["dest"])  # nothing got out of it
            return sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())

    def test_a_source_without_install_sh_is_refused(self) -> None:
        with self.assertRaisesRegex(SetupError, "has no install.sh"):
            self.fetch(tarfile.TarInfo("twinfi-1.0/README.md"))

    def test_unsafe_entries_are_refused_without_the_extraction_filters(self) -> None:
        script = tarfile.TarInfo("twinfi-1.0/install.sh")
        link = tarfile.TarInfo("twinfi-1.0/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc"
        old_tarfile = SimpleNamespace(open=tarfile.open)  # Python before 3.10.12: no data_filter
        with mock.patch.object(installation, "tarfile", old_tarfile), warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # newer ones ask for the filter
            self.assertEqual(self.fetch(script), ["twinfi-1.0/install.sh"])
            for unsafe in (tarfile.TarInfo("../out"), tarfile.TarInfo("/tmp/twinfi-out"), link):
                with self.subTest(unsafe.name), self.assertRaisesRegex(SetupError, "unsafe entry"):
                    self.fetch(script, unsafe)


class PacmanConfTests(unittest.TestCase):
    CONF = "[options]\nHoldPkg = pacman\n\n[core]\nInclude = /etc/pacman.d/mirrorlist\n"
    REPO = "\n[twinfi]\nSigLevel = Optional TrustAll\nServer = https://github.com/krotrn/twinfi/releases/download/arch-repo\n"

    def test_removes_the_appended_section(self) -> None:
        self.assertEqual(installation.without_pacman_repo(self.CONF + self.REPO), self.CONF)

    def test_keeps_what_follows_it(self) -> None:
        text = self.CONF + self.REPO + "\n#[custom]\n#Server = file:///home/custompkgs\n\n[extra]\nInclude = x\n"
        result = installation.without_pacman_repo(text)
        self.assertNotIn("twinfi", result)
        self.assertIn("#[custom]\n#Server = file:///home/custompkgs\n", result)
        self.assertIn("[extra]\nInclude = x\n", result)

    def test_removes_the_section_from_before_the_rename(self) -> None:
        self.assertEqual(
            installation.without_pacman_repo(self.CONF + self.REPO.replace("[twinfi]", "[apsta]")), self.CONF
        )

    def test_unchanged_without_the_section(self) -> None:
        self.assertEqual(installation.without_pacman_repo(self.CONF), self.CONF)

    def test_says_whether_it_removed_anything(self) -> None:
        isolate_paths(self)
        self.assertFalse(installation.remove_pacman_repo())  # not a pacman system
        paths.PACMAN_CONF.parent.mkdir(parents=True)
        paths.PACMAN_CONF.write_text(self.CONF)
        self.assertFalse(installation.remove_pacman_repo())
        paths.PACMAN_CONF.write_text(self.CONF + self.REPO)
        self.assertTrue(installation.remove_pacman_repo())
        self.assertEqual(paths.PACMAN_CONF.read_text(), self.CONF)


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        as_root(self)
        self.sh = FakeShell(["dnf"]).install(self)
        self.sh.on("/usr/bin/twinfi", "--version", stdout=f"twinfi {NEWER}\n")
        self.visible = mock.patch.object(shell, "run_visible", return_value=shell.Result([], 0, "", "")).start()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(installation, "_download", return_value=SUMS.encode()).start()
        mock.patch("twinfi_cli.cmd.install.twinfi_binary", return_value="/usr/bin/twinfi").start()

    def installed(self, method: str, root: Path = Path("/usr/lib/python3/dist-packages")) -> None:
        mock.patch.object(installation, "detect", return_value=Installation(method, root)).start()

    def commands(self) -> List[List[str]]:
        return [[str(a) for a in c.args[0]] for c in self.visible.call_args_list]

    def test_pip_and_checkout_point_elsewhere(self) -> None:
        self.installed("pip")
        code, _, err = run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("pipx upgrade", err)
        self.visible.assert_not_called()

    def test_up_to_date(self) -> None:
        self.installed("pacman")
        with mock.patch.object(
            installation, "_download", return_value=f"{'b' * 64}  twinfi-{__version__}.tar.gz".encode()
        ):
            code, out, _ = run_cli("update")
        self.assertEqual(code, 0)
        self.assertIn("latest version", out)
        self.visible.assert_not_called()

    def test_pacman(self) -> None:
        self.installed("pacman")
        code, out, _ = run_cli("upgrade")
        self.assertEqual(code, 0)
        self.assertEqual(self.commands(), [["pacman", "-Sy", "--needed", "--noconfirm", "twinfi"]])
        self.assertIn(f"twinfi {NEWER} installed", out)

    def test_deb_from_the_ppa(self) -> None:
        self.installed("deb")
        self.sh.on("apt-cache", "policy", stdout="500 https://ppa.launchpadcontent.net/krotrn/apsta/ubuntu noble/main")
        run_cli("update")
        self.assertEqual(self.commands()[-1], ["apt-get", "install", "-y", "--only-upgrade", "twinfi"])

    def test_deb_from_the_release_is_verified(self) -> None:
        self.installed("deb")
        with mock.patch.object(installation, "download_asset", return_value=Path("/tmp/x/twinfi.deb")) as download:
            run_cli("update")
        self.assertEqual(download.call_args.args[1], f"twinfi_{NEWER}-1_all.deb")
        self.assertEqual(self.commands(), [["apt-get", "install", "-y", "/tmp/x/twinfi.deb"]])

    def test_rpm_from_the_release_is_verified(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        with mock.patch.object(installation, "download_asset", return_value=Path("/tmp/x/twinfi.rpm")) as download:
            run_cli("update")
        self.assertEqual(download.call_args.args[1], f"twinfi-{NEWER}-1.noarch.rpm")
        self.assertEqual(self.commands(), [["dnf", "install", "-y", "/tmp/x/twinfi.rpm"]])

    def test_rpm_without_dnf_uses_zypper(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        self.sh.tools.discard("dnf")
        install = ["zypper", "--non-interactive", "install", "--allow-unsigned-rpm", "/tmp/x/twinfi.rpm"]
        # 106: installed, though a repository couldn't be refreshed. 4: a dependency is missing.
        for code, expected in ((0, 0), (106, 0), (4, 1)):
            self.visible.reset_mock()
            self.visible.return_value = shell.Result([], code, "", "")
            with mock.patch.object(installation, "download_asset", return_value=Path("/tmp/x/twinfi.rpm")):
                self.assertEqual(run_cli("update")[0], expected, code)
            self.assertEqual(self.commands(), [install])

    def test_rpm_from_copr(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        self.sh.on("rpm", "-q", stdout="Fedora Copr - user krotrn")
        self.assertEqual(run_cli("update")[0], 0)
        self.assertEqual(self.commands(), [["dnf", "upgrade", "--refresh", "-y", "twinfi"]])

    def test_nix_points_to_the_flake(self) -> None:
        self.installed("nix", Path("/nix/store/x/lib/python3.13/site-packages"))
        code, _, err = run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("nix flake update twinfi", err)
        self.assertIn("nixos-rebuild switch", err)
        self.visible.assert_not_called()

    def test_package_source_behind_the_release(self) -> None:
        self.installed("pacman")
        self.sh.on("/usr/bin/twinfi", "--version", stdout="twinfi 0.0.1\n")
        _, out, err = run_cli("update")
        self.assertIn("still has twinfi 0.0.1", out + err)

    def test_source_reruns_install_sh_with_the_same_prefix(self) -> None:
        self.installed("source", Path("/opt/x/lib/twinfi"))
        with mock.patch.object(installation, "fetch_source", return_value=Path("/tmp/s/twinfi")):
            run_cli("update")
        self.assertEqual(self.commands(), [["bash", "/tmp/s/twinfi/install.sh"]])
        self.assertEqual(self.visible.call_args.kwargs["env"], {"PREFIX": "/opt/x"})

    def test_needs_root(self) -> None:
        self.installed("pacman")
        with mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(run_cli("update")[0], 4)

    def test_a_checkout_is_updated_with_git(self) -> None:
        self.installed("checkout", Path("/home/u/twinfi"))
        code, _, err = run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("git -C /home/u/twinfi pull", err)
        self.visible.assert_not_called()

    def test_a_release_without_a_deb(self) -> None:
        self.installed("deb")
        sums = f"{'b' * 64}  twinfi-{NEWER}.tar.gz".encode()
        with mock.patch.object(installation, "_download", return_value=sums):
            code, _, err = run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("has no .deb package", err)
        self.visible.assert_not_called()

    def test_a_release_without_an_rpm(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        sums = f"{'b' * 64}  twinfi-{NEWER}.tar.gz".encode()
        with mock.patch.object(installation, "_download", return_value=sums):
            code, _, err = run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("has no .rpm package", err)

    def test_a_running_hotspot_keeps_the_old_version_until_restarted(self) -> None:
        self.installed("pacman")
        self.assertNotIn("after a restart", run_cli("update")[1])
        with mock.patch("twinfi_cli.cmd.install.hotspot.current", return_value=make_state()):
            self.assertIn("after a restart", run_cli("update")[1])

    def test_a_hotspot_the_package_stopped(self) -> None:
        for method, said in ((m, "starts again by itself") for m in ("pacman", "deb", "rpm")):
            self.installed(method)
            with (
                mock.patch.object(installation, "download_asset", return_value=Path("/tmp/x/twinfi.rpm")),
                mock.patch("twinfi_cli.cmd.install.hotspot.current", side_effect=[make_state(), None]),
            ):
                self.assertIn(said, run_cli("update")[1])


class UninstallTests(unittest.TestCase):
    def setUp(self) -> None:
        root = isolate_paths(self)
        as_root(self)
        self.sh = FakeShell(["dnf"]).install(self)
        self.visible = mock.patch.object(shell, "run_visible", return_value=shell.Result([], 0, "", "")).start()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(installation, "EXTRA_FILES", (root / "bash_completion.d" / "twinfi",)).start()
        self.disable = mock.patch("twinfi_cli.cmd.install.disable_boot_service").start()
        self.present = mock.patch("twinfi_cli.cmd.install.boot_service_present", return_value=False).start()
        self.conf = root / "pacman.conf"
        mock.patch.object(paths, "PACMAN_CONF", self.conf).start()
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text("{}")
        paths.LOG_PATH.write_text("log\n")
        mock.patch("twinfi_cli.core.log._stopped", threading.Event()).start()  # uninstall stops logging for the process

    def installed(self, method: str, root: Path = Path("/usr/lib/python3/dist-packages")) -> None:
        mock.patch.object(installation, "detect", return_value=Installation(method, root)).start()

    def test_asks_first(self) -> None:
        self.installed("pacman")
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value="n"):
            self.assertEqual(run_cli("uninstall")[0], 1)
        self.visible.assert_not_called()
        self.assertTrue(paths.CONFIG_PATH.exists())

    def test_needs_yes_without_a_terminal(self) -> None:
        self.installed("pacman")
        with mock.patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(run_cli("uninstall")[0], 2)
        self.visible.assert_not_called()

    def test_pacman_removes_package_repository_and_settings(self) -> None:
        self.installed("pacman")
        self.conf.write_text(PacmanConfTests.CONF + PacmanConfTests.REPO)
        code, out, _ = run_cli("uninstall", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(self.visible.call_args.args[0], ["pacman", "-Rns", "--noconfirm", "twinfi"])
        self.assertEqual(self.conf.read_text(), PacmanConfTests.CONF)
        self.assertFalse(paths.CONFIG_DIR.exists())
        self.assertFalse(paths.LOG_PATH.exists())
        self.assertIn("removed completely", out)

    def test_no_rule_lets_anyone_in_after_a_later_install(self) -> None:
        self.installed("deb")
        rule = paths.POLKIT_RULES / "49-twinfi.rules"
        rule.parent.mkdir(parents=True)
        for made in (rule, paths.NO_PASSWORD):
            made.write_text("{}")
        self.assertEqual(run_cli("uninstall", "-y", "--keep-config")[0], 0)
        self.assertFalse(rule.exists() or paths.NO_PASSWORD.exists())

    def test_holds_off_the_service_watcher_before_stopping(self) -> None:
        self.installed("deb")
        order = mock.Mock()
        with (
            mock.patch("twinfi_cli.cmd.install.hotspot.request_stop", order.request_stop),
            mock.patch("twinfi_cli.cmd.install.hotspot.stop", order.stop, create=False),
        ):
            order.stop.return_value = None
            self.assertEqual(run_cli("uninstall", "-y", "--keep-config")[0], 0)
        self.assertEqual([c[0] for c in order.mock_calls[:2]], ["request_stop", "stop"])

    def test_rpm_takes_nothing_else_along(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        self.assertEqual(run_cli("uninstall", "-y")[0], 0)
        self.assertEqual(
            self.visible.call_args.args[0],
            ["dnf", "remove", "-y", "--setopt=clean_requirements_on_remove=False", "twinfi"],
        )

    def test_rpm_without_dnf_uses_zypper(self) -> None:
        self.installed("rpm", Path("/usr/share/twinfi"))
        self.sh.tools.discard("dnf")
        self.assertEqual(run_cli("uninstall", "-y")[0], 0)
        self.assertEqual(
            self.visible.call_args.args[0], ["zypper", "--non-interactive", "remove", "--no-clean-deps", "twinfi"]
        )

    def test_nixos_stops_the_service_and_says_how_to_remove_the_package(self) -> None:
        self.installed("nix", Path("/nix/store/x/lib/python3.13/site-packages"))
        code, _, err = run_cli("uninstall", "-y")
        self.assertEqual(code, 0)
        self.visible.assert_not_called()
        self.assertIn("programs.twinfi", err)
        self.assertFalse(paths.CONFIG_DIR.exists())

    def test_keep_config(self) -> None:
        self.installed("deb")
        code, out, _ = run_cli("uninstall", "-y", "--keep-config")
        self.assertEqual(code, 0)
        self.assertEqual(self.visible.call_args.args[0], ["apt-get", "purge", "-y", "twinfi"])
        self.assertTrue(paths.CONFIG_PATH.exists())
        self.assertFalse(paths.LOG_PATH.exists())
        self.assertIn(f"usage history in {paths.DATA_DIR}", out)

    def test_asks_about_the_history_too(self) -> None:
        self.installed("deb")
        with (
            mock.patch("builtins.input", return_value="n") as asked,
            mock.patch("sys.stdin.isatty", return_value=True),
        ):
            self.assertEqual(run_cli("uninstall")[0], 1)
        self.assertIn(f"usage history ({paths.DATA_DIR})", asked.call_args.args[0])

    def test_the_schedule_goes_too(self) -> None:
        self.installed("deb")
        schedule.install(window.Schedule("08:00", "23:00", "daily"), "/usr/bin/twinfi")
        code, out, _ = run_cli("uninstall", "-y", "--keep-config")
        self.assertEqual(code, 0)
        self.assertIsNone(schedule.current())
        self.assertIn("schedule", out)

    def test_ppa_is_removed_too(self) -> None:
        self.installed("deb")
        self.sh.tools.add("add-apt-repository")
        self.sh.on("apt-cache", "policy", stdout="500 https://ppa.launchpadcontent.net/krotrn/apsta/ubuntu noble/main")
        run_cli("uninstall", "-y")
        self.assertEqual(self.visible.call_args.args[0], ["add-apt-repository", "--remove", "-y", "ppa:krotrn/apsta"])

    def test_source_runs_a_copy_of_install_sh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib" / "twinfi"
            lib.mkdir(parents=True)
            (lib / "install.sh").write_text("#!/bin/bash\n")
            self.installed("source", lib)
            run_cli("uninstall", "-y")
            argv = [str(a) for a in self.visible.call_args.args[0]]
        self.assertEqual(argv[0], "bash")
        self.assertNotEqual(argv[1], str(lib / "install.sh"))  # it deletes the installed one
        self.assertEqual(argv[2:], ["--uninstall"])
        self.assertEqual(self.visible.call_args.kwargs["env"], {"PREFIX": tmp})

    def test_a_source_install_without_install_sh_downloads_it(self) -> None:
        self.installed("source", Path("/opt/x/lib/twinfi"))  # installed before install.sh kept a copy of itself
        ran: List[bytes] = []

        def run_visible(argv: List[str], env: object = None) -> shell.Result:
            ran.append(Path(argv[1]).read_bytes())
            return shell.Result(argv, 0, "", "")

        self.visible.side_effect = run_visible
        with mock.patch.object(installation, "_download", return_value=b"#!/bin/bash\n") as download:
            self.assertEqual(run_cli("uninstall", "-y")[0], 0)
        self.assertEqual(ran, [b"#!/bin/bash\n"])
        self.assertTrue(download.call_args.args[0].endswith(f"/v{__version__}/install.sh"))

    def test_a_checkout_is_left_to_the_user(self) -> None:
        self.installed("checkout", Path("/home/u/twinfi"))
        code, out, _ = run_cli("uninstall", "-y")
        self.assertEqual(code, 0)
        self.visible.assert_not_called()
        self.assertIn("git checkout in /home/u/twinfi", out)
        self.assertFalse(paths.CONFIG_DIR.exists())

    def test_stops_the_hotspot_first(self) -> None:
        self.installed("pip")
        with mock.patch("twinfi_cli.cmd.install.hotspot.stop", return_value=make_state(ssid="Mine")):
            self.assertIn("Hotspot 'Mine' stopped", run_cli("uninstall", "-y")[1])

    def test_pip_cleans_up_and_says_how_to_remove_the_package(self) -> None:
        self.installed("pip")
        code, _, err = run_cli("uninstall", "-y")
        self.assertEqual(code, 0)
        self.visible.assert_not_called()
        self.assertIn("pipx uninstall", err)
        self.assertFalse(paths.CONFIG_DIR.exists())

    def test_package_manager_failure_stops_before_deleting_settings(self) -> None:
        self.installed("pacman")
        self.visible.return_value = shell.Result(["pacman"], 1, "", "")
        code, _, _ = run_cli("uninstall", "-y")
        self.assertEqual(code, 1)
        self.assertTrue(paths.CONFIG_PATH.exists())

    def test_boot_service_is_turned_off_only_when_there_is_one(self) -> None:
        self.installed("pip")
        run_cli("uninstall", "-y")
        self.disable.assert_not_called()
        self.present.return_value = True
        run_cli("uninstall", "-y")
        self.disable.assert_called_once()
