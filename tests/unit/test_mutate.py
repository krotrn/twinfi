"""scripts/mutate.py: the mutants it makes, and how it tests them."""

import ast
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock as mock
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / "scripts" / "mutate.py").exists():
    # Distribution package builds (e.g. Debian's pybuild) copy only the package and tests.
    raise unittest.SkipTest("the mutation script is not part of this tree")
sys.path.insert(0, str(ROOT / "scripts"))

import mutate  # noqa: E402

LIMIT = '''\
"""Is it over the limit?"""


def over(used: int, limit: int) -> bool:
    # Reaching it counts.
    return used >= limit
'''
STRONG = "self.assertEqual([over(n, 5) for n in (4, 5, 6)], [False, True, True])"
WEAK = "self.assertTrue(over(6, 5))"


def changes(source: str) -> List[Tuple[int, str]]:
    return [(mutant.line, mutant.after) for mutant in mutate.mutants(textwrap.dedent(source))]


def running(pid: int) -> bool:
    """A zombie isn't: in a container, PID 1 may never reap a process whose parent ended first."""
    try:
        return "\nState:\tZ" not in Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return False


def ends(pid: int) -> bool:
    """One that was killed may take a moment."""
    deadline = time.monotonic() + 10
    while running(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not running(pid)


class MutantTests(unittest.TestCase):
    def test_each_kind_of_change(self) -> None:
        for source, expected in (
            ("a == b", ["a != b"]),
            ("a < b <= c", ["a <= b <= c", "a < b < c"]),
            ("a is not None", ["a is None"]),
            ("a in b", ["a not in b"]),
            ("a and b", ["a or b"]),
            ("a + b", ["a - b"]),
            ("a // b", ["a * b"]),
            ("a += b", ["a -= b"]),
            ("not a", ["a"]),
            ("f(True, 3, 0.5)", ["f(False, 3, 0.5)", "f(True, 4, 0.5)", "f(True, 3, 1.5)"]),
        ):
            with self.subTest(source):
                self.assertEqual([after for _, after in changes(source)], expected)

    def test_returned_values(self) -> None:
        self.assertEqual(changes("def f():\n    return g()"), [(2, "return None")])
        self.assertEqual(changes("def f():\n    return ''"), [(2, "return None")])
        self.assertEqual(changes("def f():\n    return False"), [(2, "return True")])
        for nothing in ("return", "return None", "return ..."):
            self.assertEqual(changes(f"def f():\n    {nothing}"), [])

    def test_leaves_alone_what_no_test_can_tell(self) -> None:
        self.assertEqual(
            changes('''
                """Text: 1 == 1."""
                if TYPE_CHECKING:
                    x = 1
                def f(a: Literal[1], b: "x | y" = "text") -> Literal[2]:
                    c: Literal[3]
                if __name__ == "__main__":
                    raise SystemExit(f(1) + 1)
                '''),
            [],
        )

    def test_one_change_each_in_source_order(self) -> None:
        source = ast.unparse(ast.parse("def f(a, b):\n    if a and not b:\n        return a + 1\n    return b\n"))
        found = list(mutate.mutants(source))
        self.assertEqual([m.line for m in found], [2, 2, 3, 3, 3, 4])
        for mutant in found:  # the other lines are as they were: no change is left for the next mutant
            lines = zip(source.splitlines(), mutant.source.splitlines(), strict=True)
            self.assertEqual([(a.strip(), b.strip()) for a, b in lines if a != b], [(mutant.before, mutant.after)])

    def test_code_in_text_is_on_the_texts_line(self) -> None:
        self.assertEqual(changes('x = 0\ny = f"{a + b}"')[1][0], 2)

    def test_a_long_line_is_cut_to_the_change(self) -> None:
        before = f"x = {{{', '.join(f'{n!r}: None' for n in map(str, range(100)))}, 'last': 7}}"
        (mutant,) = mutate.mutants(before)
        self.assertLessEqual(len(mutant.after), mutate.SHOWN + 1)
        self.assertTrue(mutant.after.startswith("…") and mutant.after.endswith("'last': 8}"))

    def test_the_same_seed_picks_the_same_mutants(self) -> None:
        found = list(mutate.mutants("\n".join(f"x = {n}" for n in range(50))))
        picked = mutate.sample(found, 5, seed=1)
        self.assertEqual(len(picked), 5)
        self.assertEqual(picked, sorted(picked))  # in source order
        self.assertEqual(picked, mutate.sample(found, 5, seed=1))
        self.assertNotEqual(picked, mutate.sample(found, 5, seed=2))
        self.assertEqual(mutate.sample(found, None, seed=1), found)
        self.assertEqual(mutate.sample(found, 99, seed=1), found)


class RunTests(unittest.TestCase):
    """The script on a small checkout of its own."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.tmp = Path(tmp.name).resolve() / "checkout", Path(tmp.name).resolve() / "tmp"
        (self.root / "pkg").mkdir(parents=True)
        self.tmp.mkdir()
        for target, value in ((mutate, self.root), (tempfile, str(self.tmp))):
            patcher = mock.patch.object(target, "ROOT" if target is mutate else "tempdir", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        handler = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, handler)
        self.write("pkg/__init__.py", "")
        self.write("pkg/limit.py", LIMIT)

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text, encoding="utf-8")

    def write_test(self, check: str) -> None:
        self.write(
            "test_limit.py",
            "import unittest\nfrom pkg.limit import *\n\n\nclass Tests(unittest.TestCase):\n"
            f"    def test(self) -> None:\n        {check}\n",
        )

    def files(self) -> Dict[str, Tuple[bytes, int]]:
        """Every file of the checkout: its content and when it was written."""
        files = [path for path in self.root.rglob("*") if path.is_file()]
        return {str(path): (path.read_bytes(), path.stat().st_mtime_ns) for path in files}

    def mutate(self, *options: str, module: str = "pkg/limit.py") -> Tuple[int, str, str]:
        """Run it; the checkout must stay as it was and no copy may be left."""
        before = self.files()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mutate.main([module, "test_limit", *options])
        self.assertEqual(self.files(), before)
        self.assertEqual(list(self.tmp.iterdir()), [])
        return code, out.getvalue(), err.getvalue()

    def test_reports_the_mutants_the_tests_miss(self) -> None:
        self.write_test(WEAK)
        code, out, _ = self.mutate()
        self.assertEqual(code, 1)
        self.assertIn("pkg/limit.py:6\n  - return used >= limit\n  + return used > limit\n", out)
        self.assertNotIn("return None", out)
        self.assertIn("2 mutants: 1 killed, 0 timed out, 1 survived", out)

    def test_no_survivors(self) -> None:
        self.write_test(STRONG)
        code, out, _ = self.mutate("--jobs", "1")
        self.assertEqual(code, 0)
        self.assertIn("2 mutants: 2 killed, 0 timed out, 0 survived", out)

    def test_a_mutant_that_never_ends_is_stopped(self) -> None:
        self.write("pkg/limit.py", "def down(n):\n    while n > 0:\n        n -= 1\n    return n\n")
        self.write_test("self.assertEqual(down(3), 0)")
        started = time.monotonic()
        code, out, _ = self.mutate("--timeout", "3")
        self.assertEqual(code, 0)  # noticed, so not a survivor
        self.assertRegex(out, "[1-9] timed out")  # n += 1
        self.assertLess(time.monotonic() - started, 30)

    def test_a_process_the_tests_leave_behind_is_ended(self) -> None:
        pids = self.root.parent / "pids"
        self.write_test(f"__import__('subprocess').Popen(['sh', '-c', 'echo $$ >> {pids}; sleep 60']); {STRONG}")
        started = time.monotonic()
        code, out, _ = self.mutate()
        self.assertLess(time.monotonic() - started, 30)  # it holds the output open, but nobody waits for it
        self.assertEqual((code, " 0 timed out" in out), (0, True))
        for pid in pids.read_text().split() if pids.exists() else []:
            self.assertTrue(ends(int(pid)), pid)

    def test_a_limit(self) -> None:
        self.write_test(STRONG)
        code, out, _ = self.mutate("--limit", "1", "--seed", "3")
        self.assertEqual(code, 0)
        self.assertIn("testing 1 of 2 mutants (seed 3)", out)

    def test_tests_that_cant_tell_anything_are_refused(self) -> None:
        self.write_test("self.assertTrue(over(1, 5))")
        code, _, err = self.mutate()
        self.assertEqual(code, 2)
        self.assertIn("The tests fail without any change", err)
        self.assertIn("False is not true", err)
        self.write("test_limit.py", "import unittest\n\nclass Tests(unittest.TestCase):\n    def test(self): pass\n")
        code, _, err = self.mutate()
        self.assertEqual(code, 2)
        self.assertIn("they don't test it", err)

    def test_wrong_modules_are_refused(self) -> None:
        self.write_test(STRONG)
        self.write("README.md", "")
        for module in ("pkg/nope.py", "README.md", "/etc/passwd", str(ROOT / "scripts" / "mutate.py")):
            code, _, err = self.mutate(module=module)
            self.assertEqual((code, "No Python module" in err), (2, True), module)
        code, _, err = self.mutate(module="pkg/__init__.py")
        self.assertEqual((code, "Nothing to change" in err), (2, True))
        self.write("pkg/limit.py", "def over(:\n")
        code, _, err = self.mutate()
        self.assertEqual((code, "isn't valid Python" in err), (2, True))

    def test_wrong_options_are_refused(self) -> None:
        for option, value in (("--jobs", "0"), ("--jobs", "100000"), ("--timeout", "0"), ("--limit", "x")):
            with self.subTest(option), self.assertRaises(SystemExit) as ctx, redirect_stderr(io.StringIO()):
                mutate.main(["pkg/limit.py", "test_limit", option, value])
            self.assertEqual(ctx.exception.code, 2)

    def test_a_linked_module_is_not_written_through(self) -> None:
        target = self.root.parent / "elsewhere.py"
        target.write_text(LIMIT)
        (self.root / "pkg/limit.py").unlink()
        (self.root / "pkg/limit.py").symlink_to(target)
        self.write_test(WEAK)
        self.assertEqual(self.mutate()[0], 2)  # its file isn't in the checkout
        inside = self.root / "real.py"
        target.rename(inside)
        (self.root / "pkg/limit.py").unlink()
        (self.root / "pkg/limit.py").symlink_to(inside)
        self.mutate()  # checks that the files are as they were

    def interrupted(self, signum: signal.Signals) -> None:
        (self.root / "scripts").mkdir(exist_ok=True)
        shutil.copy(ROOT / "scripts" / "mutate.py", self.root / "scripts")
        pidfile = self.root.parent / "pid"
        # The unchanged module passes; with a mutant the test waits, so the signal comes in the middle of it.
        self.write_test(
            f"over(5, 5) and over(6, 5) or (open({str(pidfile)!r}, 'a').write(f'{{__import__(\"os\").getpid()}}\\n'), "
            "__import__('time').sleep(60))"
        )
        before = self.files()
        proc = subprocess.Popen(
            [sys.executable, str(self.root / "scripts/mutate.py"), "pkg/limit.py", "test_limit"],
            env={**os.environ, "TMPDIR": str(self.tmp), "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text()) and proc.poll() is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        proc.send_signal(signum)
        _, err = proc.communicate(timeout=30)
        self.assertEqual((proc.returncode, err.strip()), (130, "Interrupted."))
        self.assertEqual(self.files(), before)
        self.assertEqual(list(self.tmp.iterdir()), [])
        for pid in pidfile.read_text().split():
            self.assertTrue(ends(int(pid)), pid)  # the test runs ended too
        pidfile.unlink()

    def test_an_interrupted_run_cleans_up(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum.name):
                self.interrupted(signum)


if __name__ == "__main__":
    unittest.main()
