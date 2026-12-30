import ast
import os
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import Dict, List, Union

from tests.support import FakeShell, isolate_paths, start_patch
from twinfi_cli.core import fsutil, paths, selinux
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import dnsmasq, hostapd
from twinfi_cli.net.strategies import sharing

ROOT = Path(__file__).resolve().parents[2]


class SelinuxTestCase(unittest.TestCase):
    """A computer with SELinux: labels are kept by inode, as only root may set the real ones."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.turn("1")
        self.labels: Dict[int, bytes] = {}
        start_patch(self, mock.patch.object(os, "getxattr", self._get))
        start_patch(self, mock.patch.object(os, "setxattr", self._set))

    def turn(self, enforce: str) -> None:
        paths.SELINUX_DIR.mkdir(exist_ok=True)
        (paths.SELINUX_DIR / "enforce").write_text(enforce)

    def _get(self, target: Union[int, Path], name: str) -> bytes:
        self.assertEqual(name, "security.selinux")
        return self.labels.get(os.stat(target).st_ino, b"unconfined_u:object_r:var_run_t:s0:c1,c2\0")

    def _set(self, target: Union[int, Path], name: str, value: bytes) -> None:
        self.assertEqual(name, "security.selinux")
        self.labels[os.stat(target).st_ino] = value

    def kind(self, path: Path) -> str:
        return self._get(path, "security.selinux").split(b":")[2].decode()


class LabelTests(SelinuxTestCase):
    def test_only_the_type_changes(self) -> None:
        path = paths.SELINUX_DIR / "file"
        path.write_text("")
        selinux.label(path, selinux.DNSMASQ)
        self.assertEqual(self._get(path, "security.selinux"), b"unconfined_u:object_r:dnsmasq_var_run_t:s0:c1,c2\0")

    def test_a_file_has_its_label_before_it_has_its_name(self) -> None:
        target = paths.RUN_DIR / "hostapd.conf"
        found: List[str] = []

        def replace(src: str, dst: Path) -> None:
            found.append(self.kind(Path(src)))
            os.rename(src, dst)

        with mock.patch.object(os, "replace", replace):
            fsutil.atomic_write(target, "x", label=selinux.HOSTAPD)
        self.assertEqual(found, ["hostapd_var_run_t"])
        self.assertEqual(self.kind(target), "hostapd_var_run_t")

    def test_other_files_keep_the_label_of_their_directory(self) -> None:
        fsutil.atomic_write(paths.STATE_PATH, "{}")
        self.assertEqual(self.labels, {})

    def test_a_label_that_cant_be_set_stops_nothing(self) -> None:
        for error in (OSError(22, "Invalid argument"), PermissionError(13, "Permission denied")):
            with self.subTest(error), mock.patch.object(os, "setxattr", side_effect=error):
                fsutil.atomic_write(paths.HOSTAPD_CONF, "x", label=selinux.HOSTAPD)
                self.assertEqual(paths.HOSTAPD_CONF.read_text(), "x")

    def test_a_label_that_makes_no_sense_stops_nothing(self) -> None:
        with mock.patch.object(os, "getxattr", return_value=b"?"):
            fsutil.atomic_write(paths.HOSTAPD_CONF, "x", label=selinux.HOSTAPD)
        self.assertEqual(self.labels, {})

    def test_nothing_is_labelled_without_selinux(self) -> None:
        (paths.SELINUX_DIR / "enforce").unlink()
        fsutil.atomic_write(paths.HOSTAPD_CONF, "x", label=selinux.HOSTAPD)
        self.assertEqual(self.labels, {})

    def test_enforcing(self) -> None:
        self.assertTrue(selinux.enforcing())
        self.turn("0")
        self.assertFalse(selinux.enforcing())
        self.assertTrue(selinux.enabled())
        (paths.SELINUX_DIR / "enforce").unlink()
        self.assertFalse(selinux.enforcing())


class ExplainTests(SelinuxTestCase):
    DENIED = (
        "dnsmasq: cannot read /run/twinfi/dnsmasq.conf: Permission denied",
        "Could not open configuration file '/run/twinfi/hostapd.conf' for reading.",
    )

    def test_a_denial_names_selinux(self) -> None:
        for logs in self.DENIED:
            self.assertIn("ausearch", selinux.explain(f"Started.\n{logs}\n"))

    def test_other_failures_dont(self) -> None:
        self.assertEqual(selinux.explain("nl80211: Could not configure driver mode"), "")
        self.assertEqual(selinux.explain(""), "")

    def test_nor_does_a_denial_where_selinux_only_warns(self) -> None:
        self.turn("0")
        self.assertEqual(selinux.explain(self.DENIED[0]), "")

    def test_the_message_of_a_failed_start_has_it(self) -> None:
        """Not only its hints, which nobody sees when the next method works."""
        sup = mock.Mock(kind="systemd", **{"running.return_value": False, "logs.return_value": self.DENIED[0]})
        with self.assertRaises(SetupError) as failed:
            dnsmasq.start(sup, sharing.dnsmasq_daemon(), "192.168.42.1")
        self.assertIn("SELinux", failed.exception.message)


class EveryFileTests(unittest.TestCase):
    def test_all_that_hostapd_and_dnsmasq_read_is_labelled(self) -> None:
        """Without its label, a file works everywhere but where SELinux is on, so nothing else would tell."""
        found = 0
        for path in sorted((ROOT / "twinfi_cli" / "net").rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "fsutil.atomic_write"):
                    continue
                target = ast.unparse(node.args[0])
                if "HOSTAPD" in target:
                    wanted = "selinux.HOSTAPD"
                elif "DNSMASQ" in target or target == "started.conf":
                    wanted = "selinux.DNSMASQ"
                else:
                    continue
                found += 1
                label = {word.arg: ast.unparse(word.value) for word in node.keywords}.get("label")
                self.assertEqual(label, wanted, f"{path.name}:{node.lineno}")
        self.assertGreaterEqual(found, 13)


class HostapdFilesTests(SelinuxTestCase):
    def test_its_lists_and_keys_are_its_own(self) -> None:
        hostapd.write_acl_files(["02:00:00:00:00:01"], ["02:00:00:00:00:02"])
        hostapd.write_psks("Net", "password1", {"Ann": "password2"})
        for path in (paths.HOSTAPD_ACCEPT, paths.HOSTAPD_DENY, paths.HOSTAPD_PSKS):
            self.assertEqual(self.kind(path), "hostapd_var_run_t", path.name)

    def test_it_can_answer_hostapd_cli(self) -> None:
        paths.ensure_run_dir()
        sh = FakeShell().install(self)
        for _ in range(2):  # the directory is there the second time
            hostapd.stations("ap0")
        for call in sh.calls:
            self.assertEqual(call[:3], ["hostapd_cli", "-s", str(paths.HOSTAPD_CLIENT_DIR)])
        self.assertEqual(self.kind(paths.HOSTAPD_CLIENT_DIR), "hostapd_var_run_t")
        self.assertEqual(paths.HOSTAPD_CLIENT_DIR.stat().st_mode & 0o777, 0o700)

    def test_asking_brings_no_removed_directory_back(self) -> None:
        sh = FakeShell().install(self)
        hostapd.stations("ap0")
        self.assertEqual(sh.calls[0][2], str(paths.RUN_DIR))
        self.assertFalse(paths.RUN_DIR.exists())


if __name__ == "__main__":
    unittest.main()
