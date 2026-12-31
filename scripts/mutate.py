#!/usr/bin/env python3
"""Mutation test one module: change its code a little, and see whether its tests notice.

Each mutant has one change: a comparison, and/or, arithmetic operator, number,
True/False, `not` or returned value. A mutant the tests still pass with is a
survivor: a gap in the tests, or a change that makes no difference. Text isn't
changed, since most of it is messages.

    python scripts/mutate.py twinfi_cli/net/usage.py tests.unit.test_usage --limit 60

TESTS are what `python -m unittest` takes. Mutants run in temporary copies of
the checkout, never in the checkout itself. Use unit tests, as a normal user:
mutated code runs for real wherever a test doesn't stand in for the system.

Exit code: 0 no survivors, 1 survivors, 2 nothing could be tested (wrong
arguments, or tests that fail or don't use the module), 130 interrupted.
"""

from __future__ import annotations

import argparse
import ast
import os
import queue
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Callable, Dict, Iterator, List, NamedTuple, NoReturn, Optional, Sequence, Set, Tuple, Type

ROOT = Path(__file__).resolve().parents[1]
# Left out of the copies, with everything hidden (.git, .venv) except .github.
NOT_COPIED = {"__pycache__", "build", "dist", "gui-screenshots", "site", "site-src", "venv"}
KILLED, SURVIVED, TIMED_OUT = "killed", "survived", "timed out"
SHOWN = 100  # characters of a changed line to print


class MutateError(Exception):
    """The run can't tell anything about the tests."""


# ── making mutants ────────────────────────────────────────────────────────────


class Mutant(NamedTuple):
    line: int  # in the original file
    before: str  # the changed line, as ast.unparse writes it
    after: str
    source: str


COMPARISONS: Dict[Type[ast.cmpop], Type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
ARITHMETIC: Dict[Type[ast.operator], Type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Div,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Mult,
    ast.Mod: ast.Mult,
}


def _compare(node: ast.Compare) -> Iterator[ast.AST]:
    for i, op in enumerate(node.ops):
        ops = [*node.ops[:i], COMPARISONS[type(op)](), *node.ops[i + 1 :]]
        yield ast.Compare(node.left, ops, node.comparators)


def _constant(node: ast.Constant) -> Iterator[ast.AST]:
    if isinstance(node.value, bool):
        yield ast.Constant(not node.value)
    elif isinstance(node.value, (int, float)):
        yield ast.Constant(node.value + 1)


def _return(node: ast.Return) -> Iterator[ast.AST]:
    """None instead of a value; a number or True/False is changed itself."""
    if node.value is None or (isinstance(node.value, ast.Constant) and not isinstance(node.value.value, (str, bytes))):
        return
    yield ast.Return(ast.Constant(None))


def _replacements(node: ast.AST) -> Iterator[ast.AST]:
    """What to put in the place of ``node``, one mutant each."""
    if isinstance(node, ast.Compare):
        yield from _compare(node)
    elif isinstance(node, ast.BoolOp):
        yield ast.BoolOp(ast.Or() if isinstance(node.op, ast.And) else ast.And(), node.values)
    elif isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        yield ast.BinOp(node.left, ARITHMETIC[type(node.op)](), node.right)
    elif isinstance(node, ast.AugAssign) and type(node.op) in ARITHMETIC:
        yield ast.AugAssign(node.target, ARITHMETIC[type(node.op)](), node.value)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield node.operand
    elif isinstance(node, ast.Constant):
        yield from _constant(node)
    elif isinstance(node, ast.Return):
        yield from _return(node)


def _never_tested(node: ast.AST) -> bool:
    """``if TYPE_CHECKING:`` and ``if __name__ == "__main__":`` don't run in tests."""
    if not isinstance(node, ast.If):
        return False
    test = node.test.left if isinstance(node.test, ast.Compare) else node.test
    return isinstance(test, ast.Name) and test.id in ("TYPE_CHECKING", "__name__")


Put = Callable[[ast.AST], None]


def _places(parent: ast.AST, in_text: Optional[int] = None) -> Iterator[Tuple[ast.AST, int, Put]]:
    """Every node below ``parent`` in source order, with its line and how to put another in its place.
    ``in_text``: the line of the f-string around it (Python before 3.12 numbers what is in one from 1)."""
    if isinstance(parent, ast.JoinedStr) and in_text is None:
        in_text = parent.lineno
    for name, value in ast.iter_fields(parent):
        if name in ("annotation", "returns"):
            continue  # types: no test can tell
        found: List[Tuple[object, Put]] = [(value, partial(setattr, parent, name))]
        if isinstance(value, list):
            found = [(item, partial(value.__setitem__, i)) for i, item in enumerate(value)]
        for node, put in found:
            if isinstance(node, ast.AST) and not _never_tested(node):
                line: int = getattr(node, "lineno", 0)
                yield node, in_text or line, put
                yield from _places(node, in_text)


def _excerpt(before: str, after: str) -> Tuple[str, str]:
    """Both lines, cut to where they differ if they are long (a table is one line here)."""
    shorter = min(len(before), len(after))
    same = next((i for i in range(shorter) if before[i] != after[i]), shorter)
    start = max(0, same - SHOWN // 2) if max(len(before), len(after)) > SHOWN else 0
    more = "…" if start else ""
    return more + before[start : start + SHOWN].strip(), more + after[start : start + SHOWN].strip()


def mutants(source: str) -> Iterator[Mutant]:
    """Every mutant of the module ``source``, in source order."""
    tree = ast.parse(source)
    original = ast.unparse(tree).splitlines()
    for node, line, put in _places(tree):
        for replacement in _replacements(node):
            put(replacement)
            mutated = ast.unparse(tree)
            put(node)
            changed = next(((a, b) for a, b in zip(original, mutated.splitlines(), strict=False) if a != b), None)
            if changed is not None:
                yield Mutant(line, *_excerpt(*changed), mutated)


def sample(found: Sequence[Mutant], limit: Optional[int], seed: int) -> List[Mutant]:
    """``limit`` of the mutants, the same ones for the same ``seed``, still in source order."""
    if limit is None or limit >= len(found):
        return list(found)
    return [found[i] for i in sorted(random.Random(seed).sample(range(len(found)), limit))]


# ── running tests against them ────────────────────────────────────────────────


class Processes:
    """The test runs under way, so that all can be ended at once."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running: Set[subprocess.Popen[bytes]] = set()
        self.stopped = False

    def run(self, argv: Sequence[str], cwd: Path, env: Dict[str, str], timeout: Optional[float]) -> Tuple[int, str]:
        """Run ``argv``; its exit code and output. A run past ``timeout`` ends with TimeoutExpired."""
        # Not a pipe: that would stay open as long as a process the tests left behind.
        with tempfile.TemporaryFile() as output:
            with self.lock:
                if self.stopped:
                    raise MutateError("Stopped.")
                # A session of its own: ending it also ends what the tests started.
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                self.running.add(proc)
            try:
                code = proc.wait(timeout)
            finally:
                with self.lock:
                    self._kill(proc)
                    self.running.discard(proc)
                proc.wait()
            output.seek(0)
            return code, output.read().decode("utf-8", "replace")

    @staticmethod
    def _kill(proc: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # it has ended, and left nothing behind

    def stop(self) -> None:
        """End every run, and start no more."""
        with self.lock:
            self.stopped = True
            for proc in self.running:
                self._kill(proc)


def _not_copied(_directory: str, names: List[str]) -> List[str]:
    return [name for name in names if name in NOT_COPIED or (name.startswith(".") and name != ".github")]


class Bench:
    """A temporary copy of the checkout where the mutants of ``module`` (a relative path) are tested."""

    def __init__(self, directory: Path, module: Path, tests: Sequence[str], processes: Processes) -> None:
        self.tree, self.tmp = directory / "tree", directory / "tmp"
        shutil.copytree(ROOT, self.tree, ignore=_not_copied, symlinks=True)
        self.tmp.mkdir()
        self.module = self.tree / module
        self.argv = [sys.executable, "-m", "unittest", "--failfast", *tests]
        self.processes = processes
        # No bytecode: Python takes a same-sized file written in the same second for the one it compiled.
        self.env = {
            **os.environ,
            "PYTHONPATH": str(self.tree),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.tmp),
        }
        self.env.pop("PYTHONSAFEPATH", None)

    def run(self, source: str, timeout: Optional[float] = None) -> Tuple[int, str]:
        self.module.write_text(source, encoding="utf-8")
        return self.processes.run(self.argv, self.tree, self.env, timeout)

    def test(self, mutant: Mutant, timeout: float) -> str:
        try:
            code, _ = self.run(mutant.source, timeout)
        except subprocess.TimeoutExpired:
            return TIMED_OUT
        return KILLED if code else SURVIVED

    def check(self, source: str) -> float:
        """How long the tests take without a change; they must pass, and need the module."""
        started = time.monotonic()
        code, output = self.run(ast.unparse(ast.parse(source)))
        took = time.monotonic() - started
        if code:
            raise MutateError(f"The tests fail without any change:\n\n{output}")
        if self.run("raise ImportError('replaced by mutate.py')\n")[0] == 0:
            raise MutateError("The tests pass without the module: they don't test it.")
        return took


def _relative(path: str) -> Path:
    """``path``, given from here or from the checkout, relative to the checkout."""
    for candidate in (Path(path).resolve(), (ROOT / path).resolve()):
        if candidate.is_file() and candidate.suffix == ".py" and candidate.is_relative_to(ROOT):
            return candidate.relative_to(ROOT)
    raise MutateError(f"No Python module {path} in {ROOT}.")


def mutate(args: argparse.Namespace, work: Path, processes: Processes) -> int:
    """Test the mutants in copies below ``work``; the number of survivors."""
    module = _relative(args.module)
    source = (ROOT / module).read_text(encoding="utf-8")
    try:
        found = list(mutants(source))
    except SyntaxError as exc:
        raise MutateError(f"{module} isn't valid Python: {exc}") from exc
    chosen = sample(found, args.limit, args.seed)
    if not chosen:
        raise MutateError(f"Nothing to change in {module}.")

    benches: queue.SimpleQueue[Bench] = queue.SimpleQueue()
    first = Bench(work / "0", module, args.tests, processes)
    timeout: float = args.timeout or 10 + 4 * first.check(source)
    benches.put(first)
    for i in range(1, min(args.jobs, len(chosen))):
        benches.put(Bench(work / str(i), module, args.tests, processes))
    which = (
        f"{len(chosen)} of {len(found)} mutants (seed {args.seed})"
        if len(chosen) < len(found)
        else f"{len(chosen)} mutants"
    )
    print(f"{module}: testing {which}, {args.jobs} at a time, {timeout:.0f} s each at most", flush=True)

    def test(mutant: Mutant) -> str:
        bench = benches.get()
        try:
            return bench.test(mutant, timeout)
        finally:
            benches.put(bench)

    outcomes: List[str] = []
    started = time.monotonic()
    pool = ThreadPoolExecutor(args.jobs)
    try:
        for mutant, outcome in zip(chosen, pool.map(test, chosen), strict=True):
            outcomes.append(outcome)
            if outcome == SURVIVED:
                print(f"\n{module}:{mutant.line}\n  - {mutant.before}\n  + {mutant.after}", flush=True)
    finally:
        processes.stop()
        pool.shutdown(cancel_futures=True)
    counts = ", ".join(f"{outcomes.count(outcome)} {outcome}" for outcome in (KILLED, TIMED_OUT, SURVIVED))
    print(f"\n{len(outcomes)} mutants: {counts} ({time.monotonic() - started:.0f} s)")
    return outcomes.count(SURVIVED)


def _jobs(text: str) -> int:
    most = os.cpu_count() or 1
    if not text.isdecimal() or not 1 <= int(text) <= most:
        raise argparse.ArgumentTypeError(f"from 1 to {most}, one per processor")
    return int(text)


def _positive(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("a whole number from 1")
    return int(text)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("module", metavar="MODULE", help="the file to change, such as twinfi_cli/net/usage.py")
    p.add_argument("tests", metavar="TESTS", nargs="+", help="its tests, such as tests.unit.test_usage")
    p.add_argument("--limit", type=_positive, metavar="N", help="test only N mutants, picked at random")
    p.add_argument("--seed", type=int, default=0, help="which N: the same seed picks the same ones (default: 0)")
    p.add_argument(
        "--jobs", type=_jobs, default=min(2, os.cpu_count() or 1), metavar="N", help="at a time (default: 2)"
    )
    p.add_argument("--timeout", type=_positive, metavar="SECONDS", help="per mutant (default: from an unchanged run)")
    return p


def _interrupt(_signum: int, _frame: Optional[FrameType]) -> NoReturn:
    raise KeyboardInterrupt


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _interrupt)  # clean up then too
    processes = Processes()
    try:
        with tempfile.TemporaryDirectory(prefix="mutate-") as work:
            try:
                return 1 if mutate(args, Path(work), processes) else 0
            finally:
                processes.stop()
    except MutateError as exc:
        print(exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
