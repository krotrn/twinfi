"""tests/run.py: every test runs once, on several cores, and nothing that goes wrong is missed."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Tuple

from tests import run as run_tests

PASSES = "import unittest\nclass {name}(unittest.TestCase):\n"
TEST = "    def test_{number}(self):\n        open({ran!r}, 'a').write('{name}.{number}\\n'){more}\n"


class RunTestsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.ran = self.top / "ran"
        for package in ("tests", "tests/unit", "tests/integration"):
            (self.top / package).mkdir()
            (self.top / package / "__init__.py").touch()

    def suite(self, where: str, name: str, count: int, more: str = "") -> None:
        body = "".join(TEST.format(number=n, ran=str(self.ran), name=name, more=more) for n in range(count))
        (self.top / "tests" / where / f"test_{name.lower()}.py").write_text(PASSES.format(name=name) + body)

    def run_tests(self) -> Tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = run_tests.run(self.top, jobs=3, coverage=False)
        return code, out.getvalue()

    def test_every_test_runs_once(self) -> None:
        self.suite("unit", "Small", 3)
        self.suite("integration", "Big", 40)
        code, out = self.run_tests()
        self.assertEqual(code, 0, out)
        expected = [f"Small.{n}" for n in range(3)] + [f"Big.{n}" for n in range(40)]
        self.assertEqual(sorted(self.ran.read_text().split()), sorted(expected))
        self.assertRegex(out, r"43 tests ran .*OK")

    def test_a_failure_is_shown_and_the_rest_still_runs(self) -> None:
        self.suite("unit", "Fine", 2)
        self.suite("integration", "Bad", 1, "; self.fail('for a reason')")
        code, out = self.run_tests()
        self.assertEqual(code, 1)
        self.assertIn("for a reason", out)
        self.assertEqual(len(self.ran.read_text().split()), 3)

    def test_a_crash_is_a_failure(self) -> None:
        """However it ends, exit code 0 included, a test that didn't finish isn't one that passed."""
        for ending in ("; import os; os._exit(0)", "; import os; os.abort()"):
            with self.subTest(ending):
                self.suite("unit", "Gone", 2, ending)
                code, out = self.run_tests()
                self.assertEqual(code, 1, out)
                self.assertIn("0 of 2 tests", out)

    def test_a_file_that_cannot_be_imported(self) -> None:
        (self.top / "tests" / "unit" / "test_broken.py").write_text("import no_such_module\n")
        code, out = self.run_tests()
        self.assertEqual(code, 1)
        self.assertIn("no_such_module", out)

    def test_no_tests_at_all(self) -> None:
        self.assertEqual(self.run_tests()[0], 1)

    def test_skipped_tests_are_counted(self) -> None:
        self.suite("unit", "Skipping", 2, "; self.skipTest('not here')")
        code, out = self.run_tests()
        self.assertEqual(code, 0, out)
        self.assertIn("2 skipped", out)

    def test_a_file_that_skips_itself(self) -> None:
        """As those do whose files a package is built without."""
        self.suite("unit", "Fine", 2)
        (self.top / "tests" / "unit" / "test_not_here.py").write_text(
            "import unittest\nraise unittest.SkipTest('no')\n"
        )
        code, out = self.run_tests()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"3 tests ran \(1 skipped\) .*OK")
        self.assertEqual(len(self.ran.read_text().split()), 2)

    def test_this_suite_is_found_whole(self) -> None:
        batches = [test for batch in run_tests.batches(run_tests.discover(run_tests.TOP)) for test in batch]
        self.assertEqual(len(batches), len(set(batches)))
        self.assertIn(self.id(), batches)


if __name__ == "__main__":
    unittest.main()
