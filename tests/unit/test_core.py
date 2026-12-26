import io
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import Dict, List

from tests.support import as_root, isolate_paths
from twinfi_cli.core import fsutil, lock, log, output, paths, shell
from twinfi_cli.core.errors import SetupError, TwinfiError


class ShellTests(unittest.TestCase):
    def test_runs_argv_without_shell(self) -> None:
        result = shell.run([sys.executable, "-c", "import sys; print(sys.argv[1])", "$(echo hi); rm -rf /"])
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout.strip(), "$(echo hi); rm -rf /")

    def test_missing_command(self) -> None:
        result = shell.run(["twinfi-definitely-missing-tool"])
        self.assertEqual(result.returncode, 127)
        self.assertIn("not found", result.message())

    def test_timeout(self) -> None:
        result = shell.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)
        self.assertEqual(result.returncode, 124)

    def test_input_and_out(self) -> None:
        self.assertEqual(shell.out([sys.executable, "-c", "print(input())"], input="hello\n"), "hello")
        self.assertEqual(shell.out([sys.executable, "-c", "raise SystemExit(3)"]), "")

    def test_daemonizing_command_does_not_block_on_inherited_pipes(self) -> None:
        import time

        script = "import os, sys, time\nif os.fork():\n    print('parent'); sys.exit(0)\ntime.sleep(5)\n"
        started = time.monotonic()
        result = shell.run([sys.executable, "-c", script], daemonizes=True, timeout=4)
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout.strip(), "parent")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(shell.run(["twinfi-missing-tool"], daemonizes=True).returncode, 127)
        self.assertEqual(
            shell.run([sys.executable, "-c", "import time; time.sleep(3)"], daemonizes=True, timeout=0.2).returncode,
            124,
        )

    def test_a_command_gone_before_it_ran(self) -> None:
        gone = "/nonexistent/tool"  # an absolute path isn't looked up first
        for result in (shell.run([gone]), shell.run([gone], daemonizes=True), shell.run_visible([gone])):
            self.assertEqual((result.returncode, result.message()), (127, f"{gone}: command not found"))

    def test_run_visible_uses_the_terminal_and_the_extra_environment(self) -> None:
        with tempfile.TemporaryFile("w+") as terminal:
            keep = os.dup(1)
            os.dup2(terminal.fileno(), 1)
            try:
                script = "import os; print(os.environ['PREFIX'], 'PATH' in os.environ); raise SystemExit(3)"
                result = shell.run_visible([sys.executable, "-c", script], env={"PREFIX": "/opt/x"})
            finally:
                os.dup2(keep, 1)
                os.close(keep)
            terminal.seek(0)
            self.assertEqual(terminal.read(), "/opt/x True\n")
        self.assertEqual((result.returncode, result.stdout), (3, ""))
        self.assertEqual(shell.run_visible(["twinfi-missing-tool"]).returncode, 127)

    def test_check(self) -> None:
        with self.assertRaises(SetupError) as ctx:
            shell.Result(["x"], 1, "", "boom").check("Doing x")
        self.assertIn("Doing x failed: boom", ctx.exception.message)
        self.assertEqual(shell.Result(["x"], 2, "", "").message(), "exit code 2")

    def test_networkmanagers_runtime_directory(self) -> None:
        """It loads a keyfile only by the path it was built with, even where /var/run is /run."""
        self.assertEqual(paths.nm_run_dir(nixos=False), "/run/NetworkManager")
        self.assertEqual(paths.nm_run_dir(nixos=True), "/var/run/NetworkManager")

    def test_nixos_system_tools_are_found(self) -> None:
        """A service's PATH there has no firewall-cmd, for one."""
        with mock.patch.dict(os.environ, {"PATH": "/x", "TWINFI_PATH": ""}):
            self.assertIn("/run/current-system/sw/bin", shell._search_path().split(":"))

    def test_pinned_search_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tool = Path(td) / "fancytool"
            tool.write_text("#!/bin/sh\necho fake\n")
            tool.chmod(0o755)
            with mock.patch.dict(os.environ, {"TWINFI_PATH": td}):
                self.assertEqual(shell.which("fancytool"), str(tool))
                self.assertIsNone(shell.which("ls"))
                self.assertEqual(shell.out(["fancytool"]), "fake")
                self.assertTrue(shell.have("fancytool"))


class RootAloneTests(unittest.TestCase):
    """fsutil.only_root_can_replace, with a user that owns nothing standing in for root's id."""

    def setUp(self) -> None:
        self.root = isolate_paths(self).resolve()
        self.owners: Dict[str, int] = {}
        self.modes: Dict[str, int] = {}
        real = os.lstat

        def lstat(path: "os.PathLike[str]") -> os.stat_result:
            found = real(path)
            mode = stat.S_IFMT(found.st_mode) | self.modes.get(str(path), 0o755)
            return os.stat_result((mode, *found[1:4], self.owners.get(str(path), 0), *found[5:]))

        patcher = mock.patch("twinfi_cli.core.fsutil.os.lstat", side_effect=lstat)
        patcher.start()
        self.addCleanup(patcher.stop)
        for folder in ("store/x/bin", "profiles"):
            (self.root / folder).mkdir(parents=True)
        self.tool = self.root / "store/x/bin/twinfi"
        self.tool.write_text("")
        (self.root / "profiles/default-1").symlink_to("../store/x")
        (self.root / "profiles/default").symlink_to("default-1")
        self.path = self.root / "profiles/default/bin/twinfi"

    def test_a_chain_that_is_roots(self) -> None:
        self.assertTrue(fsutil.only_root_can_replace(self.path))

    def test_someone_elses_part_anywhere_in_the_chain(self) -> None:
        for part in (
            "profiles",
            "profiles/default",
            "profiles/default-1",
            "store",
            "store/x/bin",
            "store/x/bin/twinfi",
        ):
            self.owners = {str(self.root / part): 1000}
            self.assertFalse(fsutil.only_root_can_replace(self.path), part)

    def test_writable_by_others(self) -> None:
        self.modes = {str(self.root / "store"): 0o1775}  # as Nix has it: others can't replace what is root's in it
        self.assertTrue(fsutil.only_root_can_replace(self.path))
        for part, mode in (("store", 0o775), ("profiles", 0o777), ("store/x/bin/twinfi", 0o1777)):
            self.modes = {str(self.root / part): mode}
            self.assertFalse(fsutil.only_root_can_replace(self.path), part)

    def test_missing_or_endless(self) -> None:
        self.assertFalse(fsutil.only_root_can_replace(self.root / "nothing"))
        (self.root / "loop").symlink_to("loop")
        self.assertFalse(fsutil.only_root_can_replace(self.root / "loop"))


class FsUtilTests(unittest.TestCase):
    def test_atomic_write_sets_mode_and_replaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "sub" / "file"
            fsutil.atomic_write(target, "one", mode=0o600)
            fsutil.atomic_write(target, "two", mode=0o600)
            self.assertEqual(target.read_text(), "two")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(os.listdir(target.parent), ["file"])  # no temp files left

    def test_atomic_write_cleans_up_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch("os.replace", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    fsutil.atomic_write(Path(td) / "f", "x")
            self.assertEqual(os.listdir(td), [])

    def test_atomic_write_closes_the_file_when_setting_its_mode_fails(self) -> None:
        # A long-running watcher writes often: a descriptor leaked on each failure adds up.
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "f"
            before = len(os.listdir("/proc/self/fd"))
            with mock.patch("os.fchmod", side_effect=PermissionError("read-only")), self.assertRaises(PermissionError):
                fsutil.atomic_write(target, "x")
            self.assertEqual(len(os.listdir("/proc/self/fd")), before)
            self.assertEqual(os.listdir(d), [])

    def test_atomic_write_interrupted_after_the_rename_keeps_the_interruption(self) -> None:
        real_replace = os.replace

        def replace_then_interrupt(src: str, dst: Path) -> None:
            real_replace(src, dst)
            raise KeyboardInterrupt  # Ctrl+C lands just after the rename

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "f"
            with mock.patch("os.replace", side_effect=replace_then_interrupt):
                # The temp file is already gone; cleaning up must not hide the real error.
                with self.assertRaises(KeyboardInterrupt):
                    fsutil.atomic_write(target, "new")
            self.assertEqual(target.read_text(), "new")
            self.assertEqual(os.listdir(td), ["f"])

    def test_remove_missing_is_fine(self) -> None:
        fsutil.remove(Path("/nonexistent/twinfi/file"))


class RunDirTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        old = os.umask(0o077)  # sudo keeps the user's umask: a strict one is common
        self.addCleanup(os.umask, old)

    def test_anyone_can_read_the_run_dir_whatever_the_umask(self) -> None:
        # `twinfi status` and `twinfi usage` read the state in it without root.
        paths.ensure_run_dir()
        self.assertEqual(stat.S_IMODE(paths.RUN_DIR.stat().st_mode), 0o755)

    def test_a_run_dir_already_there_keeps_its_mode(self) -> None:
        paths.RUN_DIR.mkdir(mode=0o700, parents=True)  # as the administrator set it
        paths.ensure_run_dir()
        self.assertEqual(stat.S_IMODE(paths.RUN_DIR.stat().st_mode), 0o700)


class LogTests(unittest.TestCase):
    def test_root_writes_json_record(self) -> None:
        isolate_paths(self)
        as_root(self)
        log.event("INFO", "unit", nested={"a": (1, 2)}, obj=object)
        record = json.loads(paths.LOG_PATH.read_text().splitlines()[-1])
        self.assertEqual(record["event"], "unit")
        self.assertEqual(record["fields"]["nested"]["a"], [1, 2])
        self.assertIsInstance(record["fields"]["obj"], str)

    def test_unprivileged_does_not_write(self) -> None:
        isolate_paths(self)
        with mock.patch("os.geteuid", return_value=1000), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TWINFI_LOG_PATH", None)
            log.event("INFO", "unit")
        self.assertFalse(paths.LOG_PATH.exists())

    def test_rotation(self) -> None:
        isolate_paths(self)
        as_root(self)
        paths.LOG_PATH.write_text("x" * (log.MAX_BYTES + 1))
        log.event("INFO", "after-rotate")
        self.assertTrue(paths.LOG_PATH.with_name(paths.LOG_PATH.name + ".1").exists())
        self.assertIn("after-rotate", paths.LOG_PATH.read_text())

    def test_a_symlinked_log_is_not_followed(self) -> None:
        root = isolate_paths(self)
        as_root(self)
        elsewhere = root / "shadow"
        elsewhere.write_text("keep\n")
        paths.LOG_PATH.symlink_to(elsewhere)
        log.event("INFO", "unit")  # logging never breaks a command
        self.assertEqual(elsewhere.read_text(), "keep\n")  # root never appends to a file a link points at

    def test_debug_flag(self) -> None:
        with mock.patch.dict(os.environ, {"TWINFI_DEBUG": "yes"}):
            self.assertTrue(log.debug_enabled())
        with mock.patch.dict(os.environ, {"TWINFI_DEBUG": "0"}):
            self.assertFalse(log.debug_enabled())


class OutputTests(unittest.TestCase):
    def test_no_color_when_not_tty(self) -> None:
        with mock.patch.object(sys.stdout, "isatty", return_value=False):
            self.assertEqual(output.C.RED, "")

    def test_no_color_env_wins_on_tty(self) -> None:
        with mock.patch.object(sys.stdout, "isatty", return_value=True), mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(output.C.RED, "")

    def test_color_on_tty(self) -> None:
        with mock.patch.object(sys.stdout, "isatty", return_value=True), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertEqual(output.C.RED, "\033[91m")
        with self.assertRaises(AttributeError):
            output.C.PURPLE  # noqa: B018

    def test_messages_go_to_right_stream(self) -> None:
        isolate_paths(self)
        with mock.patch("sys.stdout") as out, mock.patch("sys.stderr") as errs:
            out.isatty.return_value = False
            output.ok("fine")
            output.err("bad")
            output.warn("hmm")
            output.info("fyi")
            output.head("H")
            output.detail("d")
            output.blank()
            with mock.patch.dict(os.environ, {"TWINFI_DEBUG": "1"}):
                output.dbg("debugging", k=1)
        self.assertTrue(out.write.called)
        self.assertTrue(errs.write.called)


class LockTests(unittest.TestCase):
    def test_lock_excludes_other_process(self) -> None:
        isolate_paths(self)
        probe = (
            "import sys; from fcntl import flock, LOCK_EX, LOCK_NB\n"
            "f = open(sys.argv[1], 'a+')\n"
            "try:\n flock(f.fileno(), LOCK_EX | LOCK_NB); sys.exit(1)\n"
            "except BlockingIOError:\n sys.exit(0)\n"
        )
        with lock.command_lock("test"):
            result = subprocess.run([sys.executable, "-c", probe, str(paths.LOCK_PATH)])
        self.assertEqual(result.returncode, 0)
        self.assertIn("action=test", paths.LOCK_PATH.read_text())

    def test_lock_times_out(self) -> None:
        isolate_paths(self)
        paths.RUN_DIR.mkdir(parents=True)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys,time; from fcntl import flock, LOCK_EX; f=open(sys.argv[1],'a+'); "
                + "flock(f.fileno(), LOCK_EX); print('locked', flush=True); time.sleep(5)",
                str(paths.LOCK_PATH),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdout is not None
        output = holder.stdout

        def end_holder() -> None:
            holder.kill()
            holder.wait()
            output.close()

        self.addCleanup(end_holder)
        output.readline()
        with self.assertRaises(TwinfiError):
            with lock.command_lock("test", wait_seconds=0.2):
                pass


class LibraryMessagesTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        logger = logging.getLogger("twinfi_cli")
        saved = logger.handlers[:], logger.level, logger.propagate
        self.addCleanup(self._restore, logger, *saved)

    @staticmethod
    def _restore(logger: logging.Logger, handlers: List[logging.Handler], level: int, propagate: bool) -> None:
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate

    def test_lower_layer_warnings_render_once_as_terminal_warnings(self) -> None:
        output.show_library_messages()
        output.show_library_messages()  # idempotent: one handler, one line per record
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            logging.getLogger("twinfi_cli.net.iface").warning("Could not set a MAC on %s", "wlo1_ap")
            logging.getLogger("twinfi_cli.net.iface").info("not shown")
        self.assertEqual(err.getvalue().count("Could not set a MAC on wlo1_ap"), 1)
        self.assertNotIn("not shown", err.getvalue())


class MachineOutputTests(unittest.TestCase):
    def test_json_mode_moves_messages_to_stderr(self) -> None:
        with (
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            with output.machine_output():
                output.info("progress")
                output.ok("done")
                output.head("Title")
                output.detail("more")
                output.blank()
            output.info("after the block")  # the mode doesn't outlive the command
        self.assertEqual(out.getvalue().strip(), "→  after the block")
        self.assertIn("progress", err.getvalue())
        self.assertIn("done", err.getvalue())


if __name__ == "__main__":
    unittest.main()
