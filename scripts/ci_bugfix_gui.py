"""Select and replay changed New UI tests for the bugfix red-green gate."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TypedDict

from scripts.ci_bugfix_verdict import ReplayRunResult

GUI_ROOT = PurePosixPath("gui/next")
GUI_TEST_ROOT = GUI_ROOT / "tests"
SCRIPTS = Path(__file__).resolve().parent
SETUP_TIMEOUT_SECONDS = 180


class BrowserDiff(TypedDict):
    file: str
    before: str
    after: str
    removed: list[int]
    added: list[int]


def select_gui_test_files(entries: Sequence[tuple[str, str]]) -> list[str]:
    return [
        path
        for status, path in entries
        if status != "D"
        and PurePosixPath(path).parent == GUI_TEST_ROOT
        and path.endswith((".test.ts", ".browser.mjs"))
    ]


def _setup(command: list[str], cwd: Path, *, input_text: str | None = None) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=SETUP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"{' '.join(command)} failed in {cwd} (exit {result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout


def prepare_gui(tree: Path, targets: Sequence[str]) -> None:
    root = tree / GUI_ROOT
    _setup(["npm", "ci", "--ignore-scripts"], root)
    if any(path.endswith(".browser.mjs") for path in targets):
        _setup(["node", "node_modules/playwright/cli.js", "install", "chromium"], root)


def browser_name_patterns(
    tree: Path, changes: Sequence[BrowserDiff]
) -> dict[str, str | None]:
    if not changes:
        return {}
    patterns: dict[str, str | None] = json.loads(
        _setup(
            ["node", str(SCRIPTS / "ci_bugfix_browser_names.mjs")],
            tree / GUI_ROOT,
            input_text=json.dumps(changes),
        )
    )
    return patterns


def parse_node_report(
    stdout: str, stderr: str, exit_code: int, timed_out: bool
) -> ReplayRunResult:
    passed: set[tuple[str, str]] = set()
    failed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    errors: list[tuple[str, str, str]] = []
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if timed_out:  # A killed reporter may leave a partial final line.
                break
            raise
        file, name, status = record["file"], record["name"], record["status"]
        key = (f"{file}.{record['line']}:{record['column']}", name)
        if status == "pass":
            passed.add(key)
        elif status == "fail":
            failed.add(key)
        elif status == "skip":
            skipped.add(key)
        elif status == "timeout":
            timed_out = True
        elif status == "error":
            # Correlate load/setup failures with any named test in this file.
            errors.append(("", file, record["message"]))
    return ReplayRunResult(
        passed=frozenset(passed),
        failed=frozenset(failed),
        skipped=frozenset(skipped),
        collection_errors=tuple(errors),
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
    )


def _run_node(
    tree: Path,
    side: str,
    targets: Sequence[str],
    options: Sequence[str],
    timeout: float,
) -> ReplayRunResult:
    command = [
        "node",
        *options,
        "--test",
        "--test-concurrency=1",
        f"--test-reporter={SCRIPTS / 'ci_bugfix_node_reporter.mjs'}",
        "--",
        *(str(PurePosixPath(path).relative_to(GUI_ROOT)) for path in targets),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=tree / GUI_ROOT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        run = parse_node_report(
            completed.stdout, completed.stderr, completed.returncode, False
        )
    except subprocess.TimeoutExpired as exc:
        run = parse_node_report(
            (exc.stdout or b"").decode("utf-8", errors="replace"),
            (exc.stderr or b"").decode("utf-8", errors="replace"),
            -1,
            True,
        )
    print(
        f"New UI {side}: {', '.join(targets)}: {len(run.passed)} passed, "
        f"{len(run.failed)} failed, {len(run.skipped)} skipped, "
        f"{len(run.collection_errors)} setup/load errors "
        f"(exit {run.exit_code}{', timeout' if run.timed_out else ''})"
    )
    if run.exit_code:
        for line in run.stdout.splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record["status"] in {"fail", "error", "timeout"}:
                print(f"  {record['name']}: {record['message']}")
        if run.stderr:
            print(run.stderr.rstrip())
    return run


def run_gui_tests(
    tree: Path,
    side: str,
    targets: Sequence[str],
    patterns: dict[str, str | None],
    timeout: float,
) -> list[ReplayRunResult]:
    runs = []
    unit_files = [path for path in targets if path.endswith(".test.ts")]
    if unit_files:
        runs.append(
            _run_node(
                tree,
                side,
                unit_files,
                (
                    "--experimental-strip-types",
                    "--import",
                    "./tests/use-catalogues.mjs",
                ),
                timeout,
            )
        )
    # Browser suites use their existing Vite dev preview, with one dependency
    # seed per tree. Different files can require different node:test filters.
    for path in targets:
        if path.endswith(".browser.mjs"):
            pattern = patterns[path]
            options = (f"--test-name-pattern={pattern}",) if pattern else ()
            runs.append(_run_node(tree, side, [path], options, timeout))
    return runs
