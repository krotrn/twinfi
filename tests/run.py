"""Run every test on all cores: ``python3 -m tests.run [--coverage] [--jobs N]``.

The same tests as ``python3 -m unittest discover -s tests -t .``, in several processes at
the same time. It fails if a test does, and if one was found that didn't run.
Standard library only (``--coverage`` aside): distribution packages build with it.
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, NamedTuple, Sequence

TOP = Path(__file__).resolve().parents[1]
# Integration tests take long, so a class of them is split up; the unit tests' classes go together.
INTEGRATION_BATCH = 12
UNIT_BATCHES = 12
TIMEOUT = 900  # seconds for a batch; they take a few

# In a process of its own, as importing the tests here would keep them from being run for another tree.
DISCOVER = """
import json, sys, unittest
def each(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from each(test)
        else:
            yield test
loader = unittest.TestLoader()
tests = [test.id() for test in each(loader.discover("tests", top_level_dir="."))]
json.dump({"tests": tests, "errors": loader.errors}, open(sys.argv[1], "w"))
"""


class Outcome(NamedTuple):
    tests: Sequence[str]
    ran: int
    skipped: int
    ok: bool
    output: str


class DiscoveryFailed(Exception):
    """The tests couldn't be imported."""


def discover(top: Path) -> List[str]:
    """The ids of all tests of the tree ``top``."""
    with tempfile.TemporaryDirectory() as folder:
        listing = Path(folder, "tests.json")
        found = subprocess.run([sys.executable, "-c", DISCOVER, str(listing)], cwd=top, capture_output=True, text=True)
        if found.returncode != 0 or not listing.exists():
            raise DiscoveryFailed(found.stderr)
        data = json.loads(listing.read_text(encoding="utf-8"))
    if data["errors"]:
        raise DiscoveryFailed("\n".join(data["errors"]))
    return [str(test) for test in data["tests"]]


def batches(tests: Sequence[str]) -> List[List[str]]:
    """``tests`` in groups for a process each, those that take longest first."""
    classes: Dict[str, List[str]] = {}
    for test in tests:
        classes.setdefault(test.rpartition(".")[0], []).append(test)
    long, short = [], []
    for name, members in classes.items():
        if ".integration." in name:
            long += [members[start : start + INTEGRATION_BATCH] for start in range(0, len(members), INTEGRATION_BATCH)]
        else:
            short.append(members)
    long.sort(key=len, reverse=True)
    packed: List[List[str]] = [[] for _ in range(UNIT_BATCHES)]
    for members in sorted(short, key=len, reverse=True):
        min(packed, key=len).extend(members)
    return long + [batch for batch in packed if batch]


def run_batch(top: Path, tests: Sequence[str], data: Path, coverage: bool) -> Outcome:
    runner = ["coverage", "run", "--parallel-mode", "-m", "unittest"] if coverage else ["unittest"]
    env = {**os.environ, "COVERAGE_FILE": str(data / ".coverage")}
    try:
        done = subprocess.run(
            [sys.executable, "-m", *runner, *tests],
            cwd=top,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=TIMEOUT,
        )
        output, code = done.stdout, done.returncode
    except subprocess.TimeoutExpired as exc:
        printed = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout or ""
        output, code = f"{printed}\nStopped after {TIMEOUT} seconds: {' '.join(tests)}\n", 1
    ran = re.findall(r"^Ran (\d+) tests? in ", output, re.M)
    skipped = re.findall(r"^OK .*?skipped=(\d+)", output, re.M)
    number = int(ran[-1]) if ran else 0
    return Outcome(tests, number, int(skipped[-1]) if skipped else 0, code == 0 and number == len(tests), output)


def run(top: Path, *, jobs: int, coverage: bool) -> int:
    """Run the tests of the tree ``top``; the exit code."""
    began = time.monotonic()
    try:
        tests = discover(top)
    except DiscoveryFailed as exc:
        print(exc)
        return 1
    if not tests:
        print("No tests found")
        return 1
    # A module that skips itself has one stand-in for a test, "unittest.loader.ModuleSkipped.<module>". It has been
    # skipped with that, and can't be run by name.
    run_here = [test for test in tests if "ModuleSkipped." not in test]
    failed = 0
    ran = skipped = len(tests) - len(run_here)
    with tempfile.TemporaryDirectory() as folder, concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        data = Path(folder)
        waiting = [pool.submit(run_batch, top, batch, data, coverage) for batch in batches(run_here)]
        for future in concurrent.futures.as_completed(waiting):
            outcome = future.result()
            ran, skipped = ran + outcome.ran, skipped + outcome.skipped
            if not outcome.ok:
                failed += 1
                print(outcome.output)
                print(f"^ {outcome.ran} of {len(outcome.tests)} tests ran in this process\n", flush=True)
        if coverage and subprocess.run([sys.executable, "-m", "coverage", "combine", "-q", folder], cwd=top).returncode:
            failed += 1
    verdict = "FAILED" if failed or ran != len(tests) else "OK"
    print(f"{ran} tests ran ({skipped} skipped) in {time.monotonic() - began:.0f}s on {jobs} cores: {verdict}")
    return 0 if verdict == "OK" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Run every test, several at the same time.")
    parser.add_argument("--coverage", action="store_true", help="measure it, for `coverage report`")
    parser.add_argument("--jobs", type=int, default=len(os.sched_getaffinity(0)), help="processes (default: the cores)")
    args = parser.parse_args()
    return run(TOP, jobs=max(1, args.jobs), coverage=args.coverage)


if __name__ == "__main__":
    sys.exit(main())
