"""Sampled mutation testing: do the tests of a module still catch small bugs?

Applies a seeded sample of small mutations to each module (flipped
comparisons and boolean operators, inverted constants, dropped ``not`` and
dropped return values), runs only that module's covering tests against each
mutant and reports the share of mutants the tests kill. No third-party
mutation tool is needed.

Each mutant is written over the module in this checkout and the original
bytes and timestamps are restored afterwards, also on Ctrl-C. Run it in a
worktree with nothing else running there. The target module's cached bytecode
is removed before and after each mutant, and bytecode writes are disabled
while tests run, so stale ``.pyc`` files can neither mask a mutant nor
outlive it.

  python scripts/mutation_sample.py                      # the fixed sample
  python scripts/mutation_sample.py --json out/mutants.json
  python scripts/mutation_sample.py --baseline scripts/mutation_baseline.json
  python scripts/mutation_sample.py --module src/x.py --tests tests/test_x.py

See "Sampled mutation check" in docs/developer_setup.md.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import psutil

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.safe_kill import safe_killpg  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# A fixed sample of modules that #2297's test speed-ups touch, each with the
# focused tests that cover it. Keep it fixed so scores compare across PRs.
SAMPLE: dict[str, tuple[str, ...]] = {
    "src/wgsextract_cli/core/cancellable_http.py": ("tests/test_cancellable_http.py",),
    "src/wgsextract_cli/core/ref_library/downloads.py": (
        "tests/test_cancellable_http.py",
        "tests/test_download_file_http.py",
    ),
    "src/wgsextract_cli/core/download_progress.py": (
        "tests/test_download_progress.py",
    ),
    "src/wgsextract_cli/core/file_lock.py": (
        "tests/test_file_lock_shared.py",
        "tests/test_managed_binaries.py",
    ),
    "src/wgsextract_cli/commands/data_resources/vep_rs_cache.py": (
        "tests/test_vep_rs.py",
    ),
    "scripts/ci_select_tests.py": (
        "tests/test_ci_selection.py",
        "tests/test_ci_scan_cache.py",
    ),
    "scripts/ci_test_dependencies.py": (
        "tests/test_ci_changes.py",
        "tests/test_ci_scan_cache.py",
    ),
    "scripts/ci_moves.py": ("tests/test_ci_moves.py",),
}
MUTANTS_PER_MODULE = 10
SEED = 2297
# Mutated scanners must not store results in the cache that worktrees share.
MUTANT_CACHE = ROOT / "out" / "mutation-cache"

_FLIPPED_COMPARISONS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.Gt: ast.LtE,
    ast.LtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}


class Mutator(ast.NodeTransformer):
    """Count mutation sites in visiting order; with ``target``, mutate that one."""

    def __init__(self, target: int | None = None) -> None:
        self.target = target
        self.sites: list[str] = []

    def _site(self, node: ast.AST, label: str) -> bool:
        self.sites.append(f"{getattr(node, 'lineno', 0)}: {label}")
        return len(self.sites) - 1 == self.target

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        for index, op in enumerate(node.ops):
            flipped = _FLIPPED_COMPARISONS[type(op)]
            if self._site(node, f"{type(op).__name__} -> {flipped.__name__}"):
                node.ops[index] = flipped()
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        self.generic_visit(node)
        swapped = ast.Or if isinstance(node.op, ast.And) else ast.And
        if self._site(node, f"{type(node.op).__name__} -> {swapped.__name__}"):
            node.op = swapped()
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.op, ast.Not) and self._site(node, "drop not"):
            return node.operand
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, bool):
            if self._site(node, f"{node.value} -> {not node.value}"):
                node.value = not node.value
        elif isinstance(node.value, int) and self._site(
            node, f"{node.value} -> {node.value + 1}"
        ):
            node.value += 1
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        self.generic_visit(node)
        dropped = node.value is None or (
            isinstance(node.value, ast.Constant) and node.value.value is None
        )
        if not dropped and self._site(node, "return None"):
            node.value = ast.Constant(None)
        return node

    def visit_FunctionDef(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.AST:
        annotation = node.returns
        node.returns = None
        self.generic_visit(node)
        node.returns = annotation
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    # Annotations and docstrings hold no behaviour worth mutating.
    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        return node


def mutation_sites(source: str) -> list[str]:
    mutator = Mutator()
    mutator.visit(ast.parse(source))
    return mutator.sites


def mutant(source: str, site: int | None) -> str:
    """The module with one site mutated (None: unmutated, as unparsed)."""
    tree = ast.parse(source)
    if site is not None:
        tree = Mutator(site).visit(tree)
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def sample(module: str, source: str, count: int, seed: int) -> list[int]:
    sites = mutation_sites(source)
    rng = random.Random(f"{seed}:{module}")
    return sorted(rng.sample(range(len(sites)), min(count, len(sites))))


@dataclass
class Mutant:
    site: str
    killed: bool
    seconds: float


@dataclass
class ModuleScore:
    module: str
    sha256: str
    tests: list[str]
    sites: int
    mutants: list[Mutant]

    @property
    def killed(self) -> int:
        return sum(mutant.killed for mutant in self.mutants)


def invalidate_bytecode(path: Path) -> None:
    """Remove cached bytecode for ``path`` so imports read the current source."""
    candidates = {path, path.resolve()}
    cache_dirs = {candidate.parent / "__pycache__" for candidate in candidates}
    if sys.implementation.cache_tag is not None:
        prefixes = {
            None,
            sys.pycache_prefix,
            os.environ.get("PYTHONPYCACHEPREFIX") or None,
        }
        saved_prefix = sys.pycache_prefix
        try:
            for prefix in prefixes:
                sys.pycache_prefix = prefix
                for candidate in candidates:
                    cache_dirs.add(
                        Path(importlib.util.cache_from_source(str(candidate))).parent
                    )
        finally:
            sys.pycache_prefix = saved_prefix
    stem_prefixes = tuple(f"{candidate.stem}." for candidate in candidates)
    for cache_dir in cache_dirs:
        if not cache_dir.is_dir():
            continue
        for entry in cache_dir.iterdir():
            if entry.suffix == ".pyc" and entry.name.startswith(stem_prefixes):
                with suppress(OSError):
                    entry.unlink(missing_ok=True)


@contextmanager
def replaced(path: Path, text: str) -> Iterator[None]:
    """Put ``text`` in ``path``; restore its bytes and times, even on SIGTERM."""
    original = path.read_bytes()
    times = path.stat()

    def interrupted(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        path.write_text(text, encoding="utf-8")
        invalidate_bytecode(path)
        yield
    finally:
        path.write_bytes(original)
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        invalidate_bytecode(path)
        signal.signal(signal.SIGTERM, previous)


def _posix_group_descendants(pgid: int) -> list[psutil.Process]:
    descendants: list[psutil.Process] = []
    if sys.platform != "win32":
        try:
            safe_killpg(pgid, 0)
        except ProcessLookupError:
            return descendants
        except PermissionError:
            pass
        for pid in psutil.pids():
            if pid == pgid:
                continue
            with suppress(ProcessLookupError, PermissionError, psutil.Error):
                if os.getpgid(pid) == pgid:
                    descendants.append(psutil.Process(pid))
    return descendants


def _descendant_is_alive(descendant: psutil.Process) -> bool:
    try:
        return bool(
            descendant.is_running() and descendant.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Kill the process group, reap its leader and wait for descendants to exit."""
    try:
        if sys.platform == "win32":
            if process.returncode is not None:
                return
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()
            with suppress(OSError):
                process.wait(timeout=10)
            return
        pgid = process.pid
        # macOS can stop reporting group membership before a dying orphan's
        # status changes to zombie or its PID disappears.
        descendants = _posix_group_descendants(pgid)
        with suppress(ProcessLookupError, PermissionError):
            safe_killpg(pgid, signal.SIGKILL)
        with suppress(OSError):
            process.wait()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            descendants = [
                child for child in descendants if _descendant_is_alive(child)
            ]
            if not descendants:
                # Also check for members that forked after the snapshot.
                try:
                    safe_killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    break
            time.sleep(0.01)
    finally:
        if process.stderr is not None:
            with suppress(OSError):
                process.stderr.close()


def run_tests(
    tests: list[str], timeout: float, *, allow_collection_errors: bool = False
) -> tuple[bool, float]:
    """Whether the tests pass, and how long they took."""
    environment = dict(
        os.environ, PYTHONDONTWRITEBYTECODE="1", XDG_CACHE_HOME=str(MUTANT_CACHE)
    )
    command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
    if allow_collection_errors:
        # Turn mutant-broken imports during collection into rc 1 (a kill),
        # while genuine interruptions (2) and usage/config errors (4) still abort.
        command.append("--continue-on-collection-errors")
    command.extend(tests)
    stderr_target = subprocess.PIPE if allow_collection_errors else subprocess.DEVNULL
    started = time.monotonic()
    if sys.platform == "win32":
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            start_new_session=True,
        )
    timed_out = False
    try:
        _, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _terminate_process_group(process)
    if timed_out:  # A hang the tests notice is a kill.
        return False, time.monotonic() - started
    if (
        allow_collection_errors
        and process.returncode == 4
        and b"ImportError while loading conftest" in (stderr or b"")
    ):
        return False, time.monotonic() - started
    if process.returncode not in {0, 1}:
        raise SystemExit(
            f"pytest exited {process.returncode} for {' '.join(tests)}; "
            "fix the test selection before scoring mutants."
        )
    return process.returncode == 0, time.monotonic() - started


def score(module: str, tests: list[str], count: int, seed: int) -> ModuleScore:
    path = ROOT / module
    source = path.read_text(encoding="utf-8")
    with replaced(path, mutant(source, None)):
        passed, seconds = run_tests(tests, timeout=3600)
    if not passed:
        raise SystemExit(f"{' '.join(tests)} fail on unmutated {module}.")
    labels = mutation_sites(source)
    mutants = []
    for site in sample(module, source, count, seed):
        with replaced(path, mutant(source, site)):
            survived, took = run_tests(
                tests,
                timeout=max(60.0, 3 * seconds),
                allow_collection_errors=True,
            )
        mutants.append(Mutant(labels[site], not survived, round(took, 1)))
        state = "survived" if survived else "killed"
        print(f"  {module}:{labels[site]}: {state}", flush=True)
    digest = hashlib.sha256(source.encode()).hexdigest()
    return ModuleScore(module, digest, tests, len(labels), mutants)


def compare(
    scores: list[ModuleScore],
    baseline: dict[str, dict[str, Any]],
    *,
    seed: int | None = None,
    baseline_seed: int | None = None,
) -> list[str]:
    """Modules whose tests kill fewer mutants than the baseline recorded."""
    worse = []
    for result in scores:
        before = baseline.get(result.module)
        if before is None:
            continue
        before_mutants = before["mutants"]
        killed_before = sum(m["killed"] for m in before_mutants)
        same_seed = seed is None or baseline_seed is None or seed == baseline_seed
        same_sites = [m.site for m in result.mutants] == [
            m["site"] for m in before_mutants
        ]
        same_sample = result.sha256 == before["sha256"] and same_seed and same_sites
        if same_sample:
            if result.killed < killed_before:
                worse.append(f"{result.module}: {result.killed} < {killed_before}")
        elif not result.mutants:
            if result.sites > 0 and killed_before > 0:
                worse.append(
                    f"{result.module}: 0/0 < {killed_before}/{len(before_mutants)} "
                    "(sample changed)"
                )
        elif result.killed * len(before_mutants) < killed_before * len(result.mutants):
            reason = (
                "source changed"
                if result.sha256 != before["sha256"]
                else "sample changed"
            )
            worse.append(
                f"{result.module}: {result.killed}/{len(result.mutants)} < "
                f"{killed_before}/{len(before_mutants)} ({reason})"
            )
    return worse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--module", action="append", help="module to mutate")
    parser.add_argument("--tests", nargs="+", help="tests for --module")
    parser.add_argument("--mutants", type=int, default=MUTANTS_PER_MODULE)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--json", type=Path, help="write the scores here")
    parser.add_argument(
        "--baseline", type=Path, help="fail if a module kills fewer than this"
    )
    args = parser.parse_args(argv)
    if args.mutants < 1:
        parser.error("--mutants must be at least 1")
    if args.tests and not args.module:
        parser.error("--tests needs --module")
    if (
        args.module
        and not args.tests
        and any(module not in SAMPLE for module in args.module)
    ):
        parser.error("--tests is required for modules outside SAMPLE")
    modules = (
        {module: tuple(args.tests or SAMPLE[module]) for module in args.module}
        if args.module
        else SAMPLE
    )
    scores = []
    try:
        for module, tests in modules.items():
            scores.append(score(module, list(tests), args.mutants, args.seed))
    finally:
        shutil.rmtree(MUTANT_CACHE, ignore_errors=True)
    print(f"{'module':<52} killed  rate")
    for result in scores:
        rate = result.killed / len(result.mutants) if result.mutants else 1.0
        print(
            f"{result.module:<52} {result.killed:>2}/{len(result.mutants):<3} {rate:.0%}"
        )
        for item in result.mutants:
            if not item.killed:
                print(f"    survived {item.site}")
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "seed": args.seed,
            "modules": {
                result.module: {**asdict(result), "killed": result.killed}
                for result in scores
            },
        }
        args.json.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        worse = compare(
            scores,
            baseline["modules"],
            seed=args.seed,
            baseline_seed=baseline.get("seed"),
        )
        for line in worse:
            print(f"mutation score dropped: {line}")
        return 1 if worse else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
