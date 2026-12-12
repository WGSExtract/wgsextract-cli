"""Select and replay changed New UI tests for the bugfix red-green gate."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict

from scripts.ci_bugfix_verdict import CaseKey, ReplayRunResult

GUI_ROOT = PurePosixPath("gui/next")
GUI_TEST_ROOT = GUI_ROOT / "tests"
PRODUCTION_PICKER = str(GUI_TEST_ROOT / "web-path-picker.browser.mjs")
SCRIPTS = Path(__file__).resolve().parent
SETUP_TIMEOUT_SECONDS = 180


class GuiTestDiff(TypedDict):
    file: str
    before: str
    after: str | None


class GuiTestCase(TypedDict):
    name: str
    line: int
    column: int


def _is_unit_test(path: str) -> bool:
    return PurePosixPath(path).match("*.test.*")


def is_gui_test_file(path: str) -> bool:
    return PurePosixPath(path).parent == GUI_TEST_ROOT and (
        _is_unit_test(path) or path.endswith(".browser.mjs")
    )


def select_gui_test_files(entries: Sequence[tuple[str, str]]) -> list[str]:
    return [
        path for status, path in entries if status != "D" and is_gui_test_file(path)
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
    if PRODUCTION_PICKER in targets:
        _setup(["npm", "ci", "--ignore-scripts"], tree / "gui/app")
    if any(path.endswith(".browser.mjs") for path in targets):
        _setup(["node", "node_modules/playwright/cli.js", "install", "chromium"], root)


def changed_gui_cases(
    tree: Path, changes: Sequence[GuiTestDiff]
) -> dict[str, list[GuiTestCase]]:
    if not changes:
        return {}
    cases: dict[str, list[GuiTestCase]] = json.loads(
        _setup(
            ["node", str(SCRIPTS / "ci_bugfix_node_cases.mjs")],
            tree / GUI_ROOT,
            input_text=json.dumps(changes),
        )
    )
    return cases


def _record_keys(record: Mapping[str, Any]) -> tuple[str, tuple[str, str], CaseKey]:
    file = str(record["file"])
    ancestry = record.get("ancestry")
    if isinstance(ancestry, list) and ancestry:
        root = ancestry[0]
        root_file = str(root.get("file") or file)
        outer_loc = f"{root_file}.{root['line']}:{root['column']}"
        outer_name = str(root["name"])
        parts: list[str] = [outer_loc, outer_name]
        for frame in ancestry[1:]:
            frame_file = str(frame.get("file") or file)
            parts.append(f"{frame_file}.{frame['line']}:{frame['column']}")
            parts.append(str(frame["name"]))
        return root_file, (outer_loc, outer_name), tuple(parts)
    name = str(record["name"])
    outer_name = str(record.get("outer_name", name))
    outer_line = record.get("outer_line", record["line"])
    outer_column = record.get("outer_column", record["column"])
    outer_loc = f"{file}.{outer_line}:{outer_column}"
    return file, (outer_loc, outer_name), (outer_loc, name)


def parse_node_report(
    stdout: str,
    stderr: str,
    exit_code: int,
    timed_out: bool,
    *,
    eligible: set[tuple[str, str]] | None = None,
) -> ReplayRunResult:
    passed: set[CaseKey] = set()
    failed: set[CaseKey] = set()
    skipped: set[CaseKey] = set()
    seen: set[CaseKey] = set()
    ambiguous: set[CaseKey] = set()
    errors: list[tuple[str, str, str]] = []
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if timed_out:  # A killed reporter may leave a partial final line.
                break
            raise
        status = record["status"]
        outer_file, outer_key, case_key = _record_keys(record)
        file_level = bool(record.get("file_level"))
        is_eligible = eligible is None or outer_key in eligible
        if is_eligible and not file_level:
            if case_key in seen:
                ambiguous.add(case_key)
            else:
                seen.add(case_key)
        if status == "timeout":
            if is_eligible or file_level:
                timed_out = True
        elif status == "error":
            if is_eligible or file_level:
                # Correlate load/setup failures with any eligible test in this file.
                errors.append(("", outer_file, record["message"]))
        elif is_eligible:
            # Identity-only "container" records (subtestsFailed / suite) are
            # tracked above for duplicate-invocation ambiguity without adding
            # assertion pass/fail evidence.
            if status == "pass":
                passed.add(case_key)
            elif status == "fail":
                failed.add(case_key)
            elif status == "skip":
                skipped.add(case_key)
    return ReplayRunResult(
        passed=frozenset(passed),
        failed=frozenset(failed),
        skipped=frozenset(skipped),
        collection_errors=tuple(errors),
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        ambiguous=frozenset(ambiguous),
    )


def _run_node(
    tree: Path,
    side: str,
    targets: Mapping[str, Sequence[GuiTestCase]],
    options: Sequence[str],
    timeout: float,
) -> ReplayRunResult:
    relative_targets = {
        str(PurePosixPath(path).relative_to(GUI_ROOT)): cases
        for path, cases in targets.items()
    }
    # Both trees run the head's declarations. Match the exact call site so a
    # same-named context test cannot supply evidence for a skipped/absent test.
    eligible = {
        (f"{path}.{case['line']}:{case['column']}", case["name"])
        for path, cases in relative_targets.items()
        for case in cases
    }
    command = [
        "node",
        *options,
        "--test",
        "--test-concurrency=1",
        f"--test-reporter={SCRIPTS / 'ci_bugfix_node_reporter.mjs'}",
        "--",
        *relative_targets,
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
            completed.stdout,
            completed.stderr,
            completed.returncode,
            False,
            eligible=eligible,
        )
    except subprocess.TimeoutExpired as exc:
        run = parse_node_report(
            (exc.stdout or b"").decode("utf-8", errors="replace"),
            (exc.stderr or b"").decode("utf-8", errors="replace"),
            -1,
            True,
            eligible=eligible,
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
                print(f"  [{record['status']}] {record['name']}: {record['message']}")
        if run.stderr:
            print(run.stderr.rstrip())
    return run


def run_gui_tests(
    tree: Path,
    side: str,
    cases_by_file: Mapping[str, list[GuiTestCase]],
    timeout: float,
    *,
    deadline: float | None = None,
) -> list[ReplayRunResult]:
    side_deadline = time.monotonic() + timeout if deadline is None else deadline
    runs: list[ReplayRunResult] = []

    def remaining_budget() -> float:
        return side_deadline - time.monotonic()

    def budget_exhausted(paths: Sequence[str]) -> ReplayRunResult:
        print(
            f"New UI {side}: {', '.join(paths)}: skipped after shared {timeout:g}s "
            "side budget was exhausted (timeout)"
        )
        return ReplayRunResult(
            passed=frozenset(),
            failed=frozenset(),
            skipped=frozenset(),
            collection_errors=(),
            exit_code=-1,
            timed_out=True,
            stderr=(
                f"Shared {timeout:g}s per-side test budget exhausted before "
                f"running {', '.join(paths)}.\n"
            ),
        )

    unit_files = {
        path: cases
        for path, cases in cases_by_file.items()
        if _is_unit_test(path) and cases
    }
    if unit_files:
        budget = remaining_budget()
        if budget <= 0:
            runs.append(budget_exhausted(list(unit_files)))
            return runs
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
                budget,
            )
        )
    # Browser suites use their existing Vite dev preview, with one dependency
    # seed per tree. Different files can require different node:test filters.
    browser_items = [
        (path, cases)
        for path, cases in cases_by_file.items()
        if path.endswith(".browser.mjs") and cases
    ]
    for index, (path, cases) in enumerate(browser_items):
        budget = remaining_budget()
        if budget <= 0:
            runs.append(
                budget_exhausted([item_path for item_path, _ in browser_items[index:]])
            )
            break
        names = dict.fromkeys(case["name"] for case in cases)
        pattern = "|".join(
            re.sub(r"([\\^$.*+?()\[\]{}|])", r"\\\1", name) for name in names
        )
        options = (f"--test-name-pattern=^(?:{pattern})$",)
        runs.append(_run_node(tree, side, {path: cases}, options, budget))
    return runs
