"""Select and replay changed Go daemon tests for the bugfix red-green gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypedDict

from scripts.ci_bugfix_gui import _decode_partial, _spawn_node, _terminate_process_group
from scripts.ci_bugfix_verdict import GO_STOPPED, CaseKey, ReplayRunResult

GO_ROOT = PurePosixPath("daemon")
# Packages that only tests import. They count as test code, so a change there
# can't pass for the fix.
GO_TEST_SUPPORT = (GO_ROOT / "internal/testhome",)
CASES_PROGRAM = Path(__file__).resolve().parent / "ci_bugfix_go_cases.go"
SETUP_TIMEOUT_SECONDS = 180
TIMEOUT_GRACE_SECONDS = 10


class GoTestDiff(TypedDict):
    file: str
    before: str
    after: str | None


class _GoSelection(TypedDict):
    tests: list[str]
    excluded: bool


@dataclass(frozen=True)
class GoCases:
    # Package directory relative to `daemon/` -> test functions to replay.
    packages: Mapping[str, tuple[str, ...]]
    # Changed files that this platform's `go test` doesn't compile.
    excluded: tuple[str, ...] = ()


def is_go_test_file(path: str) -> bool:
    pure = PurePosixPath(path)
    parts = pure.parts
    return (
        parts[:1] == GO_ROOT.parts
        and ".." not in parts
        and pure.name.endswith("_test.go")
        # The go command ignores these files and directories.
        and not any(part == "testdata" or part[0] in "._" for part in parts)
    )


def is_go_test_entry(path: str) -> bool:
    """Return whether `path` is Go test code or test data to replay on the parent."""
    pure = PurePosixPath(path)
    return is_go_test_file(path) or (
        pure.parts[:1] == GO_ROOT.parts
        and ".." not in pure.parts
        and (
            "testdata" in pure.parts[:-1]
            or any(support in pure.parents for support in GO_TEST_SUPPORT)
        )
    )


def select_go_test_files(entries: Sequence[tuple[str, str]]) -> list[str]:
    return [path for status, path in entries if status != "D" and is_go_test_file(path)]


def _go_env(tree: Path) -> dict[str, str]:
    env = {
        **os.environ,
        # Match the daemon's own CI run.
        "CGO_ENABLED": "0",
        "GOWORK": "off",
        # Daemon tests start the CLI. Use this checkout's, not an installed one.
        "PYTHONPATH": str(tree / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if sys.platform != "win32":
        # macOS can hand out a temp folder behind a symlink, and some daemon tests
        # compare resolved paths.
        env["TMPDIR"] = os.path.realpath(tempfile.gettempdir())
    # An inherited -run, -tags or -skip would change what a replay proves.
    env.pop("GOFLAGS", None)
    return env


def changed_go_cases(tree: Path, changes: Sequence[GoTestDiff]) -> GoCases:
    """Return the test functions `changes` added or edited, by package."""
    result = subprocess.run(
        ["go", "run", str(CASES_PROGRAM)],
        cwd=tree / GO_ROOT,
        input=json.dumps(changes),
        env=_go_env(tree),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=SETUP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Could not read the changed Go tests: {result.stderr}")
    selected: dict[str, _GoSelection] = json.loads(result.stdout)
    packages: dict[str, dict[str, None]] = {}
    excluded: list[str] = []
    for file, selection in selected.items():
        if not selection["tests"]:
            continue
        if selection["excluded"]:
            excluded.append(file)
            continue
        package = PurePosixPath(file).parent.relative_to(GO_ROOT).as_posix()
        packages.setdefault(package, {}).update(dict.fromkeys(selection["tests"]))
    return GoCases(
        {package: tuple(tests) for package, tests in packages.items()},
        tuple(excluded),
    )


def prepare_go(tree: Path, cases: GoCases) -> None:
    """Download modules and compile the tests outside the shared test budget."""
    # A compile error is reported by the test run itself, for its own package.
    subprocess.run(
        [
            "go",
            "test",
            "-vet=off",
            "-c",
            "-o",
            os.devnull,
            *(f"./{package}" for package in cases.packages),
        ],
        cwd=tree / GO_ROOT,
        env=_go_env(tree),
        capture_output=True,
        timeout=SETUP_TIMEOUT_SECONDS,
        check=False,
    )


def _case_key(package: str, test: str) -> CaseKey:
    """Return (package, test, "", subtest, "", ...), so parents are prefixes."""
    parts = test.split("/")
    key = [package, parts[0]]
    for part in parts[1:]:
        key += ["", part]
    return tuple(key)


def parse_go_report(
    package: str, stdout: str, stderr: str, exit_code: int, timed_out: bool
) -> ReplayRunResult:
    """Read one package's `go test -json` output.

    Only a test binary that ran to the end can supply a red. Go reports a test as
    failed before it prints that test's panic, and names a parent or parallel test
    in the panic's own output, so a failure can't be told apart from a crash in a
    binary that stopped early (a panic, `os.Exit` or a timeout).
    """
    results: dict[str, set[CaseKey]] = {"pass": set(), "fail": set(), "skip": set()}
    # Tests that failed or never finished.
    unproven: set[str] = set()
    started = finished = False
    output: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # Build errors can precede the events, and a killed run can leave a
            # partial last line.
            output.append(line)
            continue
        action = event.get("Action")
        text = event.get("Output")
        if text:
            output.append(text.rstrip("\n"))
            if text.startswith("panic: test timed out after "):
                timed_out = True
        test = event.get("Test")
        if not test:
            # The testing package prints this once every test has finished.
            finished = finished or text in ("PASS\n", "FAIL\n")
            continue
        started = True
        if action == "run":
            unproven.add(test)
        elif action in results:
            if action != "fail":
                unproven.discard(test)
            results[action].add(_case_key(package, test))
    # A parent test fails with its subtest. Keep the subtest, so the same subtest
    # must pass on head.
    failed = {
        case
        for case in results["fail"]
        if not any(
            other != case and other[: len(case)] == case for other in results["fail"]
        )
    }
    if exit_code and not finished:
        failed = set()
    text = "\n".join(output)
    errors: list[tuple[str, str, str]] = []
    if exit_code and not finished and not timed_out:
        reason = next(
            (line for line in output if line.startswith(("panic: ", "fatal error: "))),
            f"exit {exit_code}",
        )
        errors = [
            (package, _format_go_test(test), f"{GO_STOPPED}: {reason}")
            for test in sorted(unproven)
        ]
        if not started:
            detail = " | ".join((f"{text}\n{stderr}").split("\n")).strip(" |")
            errors.append(("", package, f"Go tests did not build or start: {detail}"))
    return ReplayRunResult(
        passed=frozenset(results["pass"]),
        failed=frozenset(failed),
        skipped=frozenset(results["skip"]),
        collection_errors=tuple(errors),
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=text,
        stderr=stderr,
    )


def _format_go_test(test: str) -> str:
    return test.replace("/", ".")


def _run_package(
    tree: Path, package: str, tests: Sequence[str], timeout: float
) -> ReplayRunResult:
    command = [
        "go",
        "test",
        "-json",
        "-count=1",
        # The daemon's own CI run vets the head. Vet can't supply a red.
        "-vet=off",
        f"-timeout={max(timeout, 0.001):.3f}s",
        f"-run=^({'|'.join(tests)})$",
        f"./{package}",
    ]
    process = _spawn_node(command, tree / GO_ROOT, env=_go_env(tree))
    try:
        # Let the test binary report its own timeout before stopping it.
        stdout, stderr = process.communicate(timeout=timeout + TIMEOUT_GRACE_SECONDS)
        return parse_go_report(package, stdout, stderr, process.returncode, False)
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(process)
        try:
            stdout, stderr = process.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            stdout, stderr = _decode_partial(exc.stdout), _decode_partial(exc.stderr)
        return parse_go_report(package, stdout, stderr, -1, True)
    finally:
        if process.poll() is None:
            _terminate_process_group(process)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def run_go_tests(
    tree: Path, side: str, cases: GoCases, timeout: float
) -> list[ReplayRunResult]:
    deadline = time.monotonic() + timeout
    runs: list[ReplayRunResult] = []
    for package, tests in cases.packages.items():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            runs.append(
                parse_go_report(
                    package,
                    "",
                    f"Shared {timeout:g}s per-side test budget ran out before "
                    f"{GO_ROOT}/{package}.",
                    -1,
                    True,
                )
            )
            break
        run = _run_package(tree, package, tests, remaining)
        print(
            f"Go {side}: {GO_ROOT}/{package}: {len(run.passed)} passed, "
            f"{len(run.failed)} failed, {len(run.skipped)} skipped, "
            f"{len(run.collection_errors)} build or crash errors "
            f"(exit {run.exit_code}{', timeout' if run.timed_out else ''})"
        )
        if run.exit_code:
            print(f"{run.stdout}\n{run.stderr}".strip()[-4000:], file=sys.stderr)
        runs.append(run)
    return runs
