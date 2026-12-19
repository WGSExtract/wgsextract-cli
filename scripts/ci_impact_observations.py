"""Convert pytest-cov contexts into compact, data-only test-impact evidence."""

from __future__ import annotations

import argparse
import ast
import configparser
import gzip
import hashlib
import json
import os
import platform
import subprocess
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

import pytest

if TYPE_CHECKING:
    import coverage

from scripts.ci_impact_results import file_results
from scripts.ci_impact_scopes import module_scopes

SCHEMA = 2
SOURCE = "src/wgsextract_cli/"
# Context phase written by --impact-file-contexts; one context per test file.
FILE_CONTEXT_PHASE = "file"
PHASES = {"setup", "run", "teardown", FILE_CONTEXT_PHASE}
PYTEST_CURRENT_TEST_PHASES = {"setup", "call", "teardown"}
_SUBPROCESS_COV_ENV: dict[str, str | None] | None = None


class Observations(TypedDict):
    modules: dict[str, list[str]]
    functions: dict[str, dict[str, list[str]]]
    observed_tests: list[str]
    symbol_reads: dict[str, dict[str, list[str]]]


def _context_file(context: str, tracked: set[str]) -> str | None:
    node, separator, phase = context.rpartition("|")
    if not separator or phase not in PHASES:
        if not context.endswith(")"):
            return None
        node, separator, phase = context[:-1].rpartition(" (")
        if not separator or phase not in PYTEST_CURRENT_TEST_PHASES:
            return None
    test, separator, _ = node.partition("::")
    if separator and test.startswith("tests/") and test in tracked:
        return test
    return None


def _configured_data_file(config_path: Path, root: Path) -> Path:
    if env_file := os.environ.get("COVERAGE_FILE"):
        candidate = Path(env_file)
    else:
        parser = configparser.ConfigParser()
        parser.read(config_path, encoding="utf-8")
        candidate = Path(parser.get("run", "data_file", fallback=".coverage"))
    return candidate if candidate.is_absolute() else root / candidate


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--impact-file-contexts",
        action="store_true",
        help="Record one coverage context per test file for impact observations.",
    )


class FileContextPlugin:
    """Switch the coverage context only when the running test file changes.

    The exporter reduces every context to its test file, so per-test contexts
    (``--cov-context=test``) carry identities that the observations discard.
    """

    def __init__(self, cov_plugin: Any) -> None:
        self.cov_plugin = cov_plugin
        self.test_file: str | None = None

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: Any) -> None:
        test_file = item.nodeid.partition("::")[0]
        controller = self.cov_plugin.cov_controller
        if test_file == self.test_file or controller is None or not controller.started:
            return
        controller.cov.switch_context(f"{test_file}::|{FILE_CONTEXT_PHASE}")
        self.test_file = test_file


def pytest_configure(config: Any) -> None:
    if not config.getoption("impact_file_contexts"):
        return
    if config.getoption("--cov-context", None) == "test":
        raise pytest.UsageError(
            "--impact-file-contexts replaces --cov-context=test; pass only one"
        )
    cov_plugin = config.pluginmanager.getplugin("_cov")
    if cov_plugin is None:
        raise pytest.UsageError("--impact-file-contexts requires pytest-cov --cov")
    config.pluginmanager.register(FileContextPlugin(cov_plugin), "impact_file_contexts")


def _records_contexts(config: Any) -> bool:
    return config.getoption("--cov-context", None) == "test" or bool(
        config.getoption("impact_file_contexts", False)
    )


def pytest_sessionstart(session: Any) -> None:
    """Propagate coverage config and absolute data file to child processes.

    Loaded via ``-p scripts.ci_impact_observations`` only during nightly
    ``--cov-context=test`` or ``--impact-file-contexts`` runs so PR and local
    runs incur zero overhead.
    """
    global _SUBPROCESS_COV_ENV
    config = session.config
    if not _records_contexts(config):
        return
    # Skip the xdist master so freshly spawned workers are not double-traced by
    # coverage's .pth startup hook before pytest-cov configures DistWorker.
    if not hasattr(config, "workerinput") and config.getoption("numprocesses", None):
        return
    cov_config = config.getoption("--cov-config", None)
    if not cov_config or not isinstance(cov_config, str):
        return
    root = Path(config.rootpath).resolve()
    config_path = Path(cov_config)
    if not config_path.is_absolute():
        config_path = root / config_path
    if not config_path.is_file():
        return
    data_file = _configured_data_file(config_path, root)
    _SUBPROCESS_COV_ENV = {
        "COVERAGE_PROCESS_START": os.environ.get("COVERAGE_PROCESS_START"),
        "COVERAGE_FILE": os.environ.get("COVERAGE_FILE"),
    }
    os.environ["COVERAGE_PROCESS_START"] = str(config_path.resolve())
    os.environ["COVERAGE_FILE"] = str(data_file.resolve())


def pytest_sessionfinish(session: Any) -> None:
    """Restore coverage environment variables set by ``pytest_sessionstart``."""
    del session
    global _SUBPROCESS_COV_ENV
    if _SUBPROCESS_COV_ENV is None:
        return
    previous = _SUBPROCESS_COV_ENV
    _SUBPROCESS_COV_ENV = None
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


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


def observed_files(contexts: Iterable[str], tracked: set[str]) -> set[str]:
    return {test for context in contexts if (test := _context_file(context, tracked))}


def main() -> None:
    import coverage

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--junit", type=Path)
    args = parser.parse_args()
    root = Path.cwd().resolve()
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
    }
    timings = {}
    if args.junit is not None:
        results, _ = file_results(args.junit, tracked)
        timings = {
            file: result["seconds"]
            for file, result in results.items()
            if result["passed"] or result["failed"]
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
