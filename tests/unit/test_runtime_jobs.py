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
        run = Counter(name for line in re.findall(r"^ +tests: (.*)$", workflow, re.MULTILINE) for name in line.split())
        run["hotspot.LabTest"] += 1  # first in every job
        self.assertGreater(len(written), 20)
        self.assertEqual(run, Counter(written))


if __name__ == "__main__":
    unittest.main()
