"""Convert pytest-cov contexts into compact, data-only test-impact evidence."""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import json
import platform
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    import coverage

from scripts.ci_impact_results import file_cases, file_results
from scripts.ci_impact_scopes import module_scopes
from scripts.ci_test_dependencies import is_test_filename

# Schema 3 adds excluded_tests/excluded_sources for maps from failed nightlies.
SCHEMA = 3
SOURCE = "src/wgsextract_cli/"
PHASES = {"setup", "run", "teardown"}


class Observations(TypedDict):
    modules: dict[str, list[str]]
    functions: dict[str, dict[str, list[str]]]
    observed_tests: list[str]
    symbol_reads: dict[str, dict[str, list[str]]]


def _context_file(context: str, tracked: set[str]) -> str | None:
    node, separator, phase = context.rpartition("|")
    if not separator or phase not in PHASES:
        return None
    test, separator, _ = node.partition("::")
    if separator and test.startswith("tests/") and test in tracked:
        return test
    return None


def read_observations(
    data: coverage.CoverageData, root: Path, tracked: set[str]
) -> Observations:
    modules: dict[str, list[str]] = {}
    functions: dict[str, dict[str, list[str]]] = {}
    symbol_reads: dict[str, dict[str, list[str]]] = {}
    observed_tests: set[str] = set()
    for filename in sorted(data.measured_files()):
        # Do not export checkout-external paths or the contents of tests' inputs.
        path = (root / filename).resolve()
        if not path.is_relative_to(root):
            continue
        name = path.relative_to(root).as_posix()
        if name not in tracked or path.suffix != ".py":
            continue
        hits = data.contexts_by_lineno(filename)
        source = path.read_bytes()
        scope = module_scopes(source)
        loaded: dict[int, set[str]] = defaultdict(set)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(
                node.ctx, ast.Load
            ):
                loaded[node.lineno].add(
                    node.id if isinstance(node, ast.Name) else node.attr
                )
        test_files: set[str] = set()
        by_function: dict[str, set[str]] = defaultdict(set)
        by_symbol: dict[str, set[str]] = defaultdict(set)
        # Visit innermost scopes first. An enclosing body's span includes its
        # nested definitions even though their bodies execute separately.
        owners: dict[int, str] = {}
        spans = sorted(
            (
                (body.last_line - body.first_line, body.first_line, body.last_line, fn)
                for fn, bodies in scope.functions.items()
                for body in bodies
            )
        )
        for _, first, last, fn in spans:
            for line in range(first, last + 1):
                owners.setdefault(line, fn)
        for line, contexts in hits.items():
            files = observed_files(contexts, tracked)
            test_files.update(files)
            if files:
                for symbol in loaded.get(line, ()):
                    by_symbol[symbol].update(files)
            if (
                files
                and (owner := owners.get(line))
                and len(scope.functions[owner]) == 1
            ):
                by_function[owner].update(files)
        if test_files:
            modules[name] = sorted(test_files)
            observed_tests.update(test_files)
        if by_function:
            functions[name] = {
                fn: sorted(files) for fn, files in sorted(by_function.items())
            }
        if by_symbol:
            symbol_reads[name] = {
                symbol: sorted(files) for symbol, files in sorted(by_symbol.items())
            }
    return {
        "modules": modules,
        "functions": functions,
        "observed_tests": sorted(observed_tests),
        "symbol_reads": symbol_reads,
    }


def exclude_tests(
    observations: Observations, excluded_tests: set[str]
) -> tuple[Observations, list[str]]:
    """Drop incomplete tests and every source they reached; both become unobserved."""
    excluded = sorted(
        path
        for path, tests in observations["modules"].items()
        if excluded_tests.intersection(tests)
    )
    modules = {
        path: tests
        for path, tests in observations["modules"].items()
        if path not in excluded
    }
    return {
        "modules": modules,
        "functions": {
            path: functions
            for path, functions in observations["functions"].items()
            if path not in excluded
        },
        "observed_tests": sorted(
            {test for tests in modules.values() for test in tests} - excluded_tests
        ),
        "symbol_reads": {
            path: reads
            for path, reads in observations["symbol_reads"].items()
            if path not in excluded
        },
    }, excluded


def observed_files(contexts: Iterable[str], tracked: set[str]) -> set[str]:
    return {test for context in contexts if (test := _context_file(context, tracked))}


def failed_run_exclusions(
    junit: Path, tracked: set[str], contexts: Iterable[str]
) -> set[str]:
    """Require a run context for each JUnit pass, not just one per test file."""
    ran: Counter[tuple[str, str, str]] = Counter()
    for context in contexts:
        if context.endswith("|run") and (file := _context_file(context, tracked)):
            # Pytest's JUnit classname uses dotted path/class segments; parameter
            # IDs belong to the case name and can themselves contain '::'.
            address, bracket, params = context.removesuffix("|run").partition("[")
            path, *classes, name = address.split("::")
            classname = ".".join([path.removesuffix(".py").replace("/", "."), *classes])
            ran[file, classname, name + bracket + params] += 1

    passed: set[str] = set()
    excluded: set[str] = set()
    failing: set[str] = set()
    for file, case in file_cases(junit, tracked):
        failure = case.find("failure")
        if failure is None:
            failure = case.find("error")
        if failure is not None:
            detail = failure.get("message", "")
            if "crashed while running" in f"{detail} {failure.text}".lower():
                raise ValueError(
                    "an xdist worker crashed; unrelated coverage may be missing"
                )
            if detail == "collection failure":
                raise ValueError(
                    "a failed collection cannot provide complete observations"
                )
        if file is None:
            raise ValueError(
                "a failed run needs every JUnit case mapped to a test file"
            )
        if failure is not None:
            failing.add(file)
        elif case.find("skipped") is None:
            passed.add(file)
            key = (file, case.get("classname", ""), case.get("name", ""))
            if ran[key] != 1:
                excluded.add(file)
            ran[key] = 0
    if not failing:
        raise ValueError("a failed run needs JUnit evidence of a failing test")
    return (
        excluded
        | failing
        | {
            file
            for file in tracked - passed
            if file.startswith("tests/") and is_test_filename(Path(file).name)
        }
    )


def main() -> None:
    import coverage

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--junit", type=Path)
    parser.add_argument(
        "--outcome",
        choices=("success", "failure"),
        default="success",
        help="A failed run publishes a map only with explicit evidence exclusions.",
    )
    args = parser.parse_args()
    root = Path.cwd().resolve()
    args.output.unlink(missing_ok=True)
    if not args.coverage_file.is_file():
        parser.error(f"coverage database not found: {args.coverage_file}")
    data = coverage.CoverageData(basename=str(args.coverage_file))
    data.read()
    tracked = set(
        subprocess.check_output(
            ["git", "ls-files", "-z"], text=True, encoding="utf-8"
        ).split("\0")
    )
    observations = read_observations(data, root, tracked)
    results, _ = (
        file_results(args.junit, tracked) if args.junit is not None else ({}, 0)
    )
    excluded = {file for file, result in results.items() if result["failed"]}
    previously_observed = set(observations["observed_tests"])
    if args.outcome == "failure":
        if args.junit is None:
            parser.error("a failed run needs JUnit evidence")
        try:
            excluded = failed_run_exclusions(
                args.junit, tracked, data.measured_contexts()
            )
        except ValueError as error:
            parser.error(str(error))
    observations, excluded_sources = exclude_tests(observations, excluded)
    excluded.update(previously_observed.difference(observations["observed_tests"]))
    if not observations["observed_tests"]:
        parser.error("coverage database contains no attributed test contexts")
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True, encoding="utf-8"
    ).strip()
    lock_sha256 = hashlib.sha256((root / "pixi.lock").read_bytes()).hexdigest()
    manifest = {
        "schema": SCHEMA,
        "source_sha": sha,
        "run_id": args.run_id,
        "attempt": args.attempt,
        "platform": platform.system(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "lock_sha256": lock_sha256,
        "profile": "ubuntu-x64/all/skip-independent=false",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "excluded_tests": sorted(excluded),
        "excluded_sources": excluded_sources,
    }
    timings = {
        file: result["seconds"]
        for file, result in results.items()
        if result["passed"] and file not in excluded
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.output, "wt", encoding="utf-8") as stream:
        json.dump(
            {"manifest": manifest, **observations, "seconds": timings},
            stream,
            separators=(",", ":"),
        )


if __name__ == "__main__":
    main()
