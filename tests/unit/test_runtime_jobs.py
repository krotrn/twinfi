"""The runtime workflow runs every runtime test: each class is in exactly one of its jobs."""

import re
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "runtime.yml"


@unittest.skipUnless(WORKFLOW.exists(), "packages are built without .github")
class RuntimeJobsTest(unittest.TestCase):
    def test_every_runtime_test_is_in_one_job(self) -> None:
        written = [
            f"{file.stem[len('test_') : -len('_runtime')]}.{name}"
            for file in (ROOT / "tests" / "runtime").glob("test_*_runtime.py")
            for name in re.findall(r"^class (\w+Test)\(", file.read_text(encoding="utf-8"), re.MULTILINE)
        ]
        workflow = WORKFLOW.read_text(encoding="utf-8")
        lists = re.findall(r"^ +tests: (?:>-\n)?((?:.*\n)(?: +\w+\.\w.*\n)*)", workflow, re.MULTILINE)
        run = Counter(name for tests in lists for name in tests.split())
        run["hotspot.LabTest"] += 1  # first in every job
        run["init.InitServiceTest"] += workflow.count(
            "run.sh ${{ matrix.distribution }} tests.runtime.test_init_runtime"
        )
        self.assertGreater(len(written), 20)
        self.assertEqual(run, Counter(written))

    def test_what_a_job_sets_reaches_the_tests(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("sudo -E", workflow, "Ubuntu 26.04's sudo ignores it")
        told = {name for names in re.findall(r"--preserve-env=(\S+)", workflow) for name in names.split(",")}
        self.assertLessEqual(set(re.findall(r"\b(TWINFI_(?:RT|LAB)_\w+)(?:: |=)", workflow)), told)


if __name__ == "__main__":
    unittest.main()
