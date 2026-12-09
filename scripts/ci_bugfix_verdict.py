"""Verdict rules for the bugfix red->green check (#2290).

`parent` is the commit the changed tests are replayed on: the merge-base of
`--base` and `--head`. In CI, `--base HEAD^1` on the merge commit makes it the
current tip of the PR's base branch.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from scripts.ci_bugfix_policy import EXEMPT_LABEL, issues_phrase

# Path parts that mark a test directory in any language (tests/, gui/app/tests/,
# packaging/windows/tests/).
TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
TEST_FILE_SUFFIXES = (".test.mjs", ".test.js", ".test.ts", ".spec.ts", ".spec.js")
STDERR_TAIL_LINES = 5

VerdictClass = Literal[
    # pass: at least one changed test fails on the parent and passes on head
    "red-green",
    # pass, weak: a module with a test that passed on head failed to collect on
    # the parent
    "red-green-collection",
    # neutral: nothing this runner can verify
    "no-product-change",
    "no-tests",
    "no-head-passes",
    "head-timeout",
    "green-green-skipped",
    "parent-skipped",
    "parent-timeout",
    "parent-error",
    # fail: a product change whose changed tests miss the bug or fail on head
    "green-green",
    "head-failed",
]
VerdictOutcome = Literal["pass", "neutral", "fail"]
RECOVERY_HINT = (
    "Add or strengthen a test that reproduces the bug on the parent, or apply "
    f"the '{EXEMPT_LABEL}' label with a 'No-regression-test: <reason>' line in "
    "the PR body and re-run the failed job."
)


@dataclass(frozen=True)
class PytestRunResult:
    passed: frozenset[tuple[str, str]]
    failed: frozenset[tuple[str, str]]
    skipped: frozenset[tuple[str, str]]
    collection_errors: tuple[tuple[str, str, str], ...]
    exit_code: int
    timed_out: bool
    stdout: str = ""
    stderr: str = ""

    @property
    def has_testcases(self) -> bool:
        return bool(
            self.passed or self.failed or self.skipped or self.collection_errors
        )


@dataclass(frozen=True)
class RedGreenVerdict:
    outcome: VerdictOutcome
    classification: VerdictClass
    summary: str
    targets: tuple[str, ...] = ()
    red_tests: tuple[str, ...] = ()
    collection_errors: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.outcome != "fail"


def is_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return any(part in TEST_DIR_NAMES for part in parts[:-1]) or name.endswith(
        TEST_FILE_SUFFIXES
    )


def is_docs_path(path: str) -> bool:
    return PurePosixPath(path).suffix.casefold() == ".md"


def product_paths(paths: Sequence[str]) -> list[str]:
    """Return changed paths that are neither tests nor Markdown docs."""
    return [path for path in paths if not (is_test_path(path) or is_docs_path(path))]


def no_product_change_verdict(paths: Sequence[str]) -> RedGreenVerdict | None:
    if product_paths(paths):
        return None
    return RedGreenVerdict(
        outcome="neutral",
        classification="no-product-change",
        summary=(
            f"Neutral: all {len(paths)} changed path(s) are tests or Markdown "
            "docs, so the parent has the same product code and cannot go red."
        ),
    )


def no_python_tests_verdict(
    paths: Sequence[str], bug_issues: Sequence[int]
) -> RedGreenVerdict:
    other_tests = [
        path for path in paths if is_test_path(path) and not path.endswith(".py")
    ]
    if other_tests:
        detail = (
            "only non-Python tests changed ("
            + ", ".join(other_tests[:3])
            + (", ..." if len(other_tests) > 3 else "")
            + "); this runner checks Python tests only"
        )
    else:
        detail = "no test under tests/ changed"
    return RedGreenVerdict(
        outcome="neutral",
        classification="no-tests",
        summary=f"Neutral: PR closes {issues_phrase(bug_issues)}, but {detail}.",
    )


def parse_junit(
    junit_path: Path,
) -> tuple[
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    tuple[tuple[str, str, str], ...],
]:
    if not junit_path.is_file():
        return frozenset(), frozenset(), frozenset(), ()
    root = ET.parse(junit_path).getroot()
    passed: set[tuple[str, str]] = set()
    failed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    collection_errors: list[tuple[str, str, str]] = []
    for case in root.iter("testcase"):
        classname = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        key = (classname, name)
        error = case.find("error")
        failure = case.find("failure")
        skip = case.find("skipped")
        if error is not None:
            message = error.attrib.get("message", "") or (error.text or "")
            if classname == "" or "collection" in message.casefold():
                collection_errors.append((classname, name, message.strip()))
            else:
                failed.add(key)
        elif failure is not None:
            failed.add(key)
        elif skip is not None:
            skipped.add(key)
        else:
            passed.add(key)
    return (
        frozenset(passed),
        frozenset(failed),
        frozenset(skipped),
        tuple(collection_errors),
    )


def _format_case(case: tuple[str, str]) -> str:
    classname, name = case
    return f"{classname}::{name}" if classname else name


def _case_id(case: tuple[str, str]) -> str:
    return ".".join(part for part in case if part)


def _correlated_collection_errors(
    head_run: PytestRunResult, parent_run: PytestRunResult
) -> tuple[tuple[tuple[str, str, str], ...], int]:
    """Return parent collection errors covering a HEAD pass, and those passes.

    JUnit names a collection error by its dotted module or package
    (`tests.test_calc`), the prefix of the `classname` of each test in it.
    """
    head_ids = [_case_id(case) for case in head_run.passed]
    correlated: list[tuple[str, str, str]] = []
    covered: set[str] = set()
    for error in parent_run.collection_errors:
        prefix = _case_id((error[0], error[1]))
        hits = {
            case_id
            for case_id in head_ids
            if prefix and (case_id == prefix or case_id.startswith(prefix + "."))
        }
        if hits:
            correlated.append(error)
            covered |= hits
    return tuple(correlated), len(covered)


def _stderr_tail(run: PytestRunResult) -> str:
    text = (run.stderr or run.stdout).strip()
    lines = [line for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-STDERR_TAIL_LINES:]) or "no output"


def evaluate_red_green(
    head_run: PytestRunResult,
    parent_run: PytestRunResult | None,
    *,
    targets: Sequence[str],
    parent_sha: str,
    bug_issues: Sequence[int] = (),
    widened: bool = False,
) -> RedGreenVerdict:
    """Classify head and parent runs of the changed tests of a product change.

    `widened` marks targets that include whole modified modules or helper
    consumers, whose run can exceed the budget without any test failing.
    """
    target_tuple = tuple(targets)
    parent = parent_sha[:12]
    if head_run.timed_out and widened:
        return RedGreenVerdict(
            outcome="neutral",
            classification="head-timeout",
            summary=(
                "Neutral (budget exceeded): the changed tests, widened to whole "
                "modules or helper consumers, timed out on HEAD."
            ),
            targets=target_tuple,
        )
    if head_run.timed_out:
        return RedGreenVerdict(
            outcome="fail",
            classification="head-failed",
            summary="Changed tests timed out on HEAD.",
            targets=target_tuple,
        )
    if (
        head_run.collection_errors
        or head_run.failed
        or head_run.exit_code not in (0, 5)
    ):
        return RedGreenVerdict(
            outcome="fail",
            classification="head-failed",
            summary=(
                "Changed tests did not pass cleanly on HEAD "
                f"(exit {head_run.exit_code}, failed={len(head_run.failed)}, "
                f"collection_errors={len(head_run.collection_errors)})."
            ),
            targets=target_tuple,
        )
    if not head_run.passed:
        return RedGreenVerdict(
            outcome="neutral",
            classification="no-head-passes",
            summary=(
                f"Neutral: all {len(head_run.skipped)} changed test(s) were "
                "skipped or uncollected on this runner (for example "
                "Windows-only tests or tests needing tools not installed here)."
            ),
            targets=target_tuple,
        )
    if parent_run is None:
        raise ValueError("A passing HEAD run needs a parent run to compare")
    red_cases = sorted(head_run.passed & parent_run.failed)
    if red_cases:
        formatted = tuple(_format_case(case) for case in red_cases)
        return RedGreenVerdict(
            outcome="pass",
            classification="red-green",
            summary=(
                f"Red->green verified against parent {parent}: "
                f"{len(formatted)} test(s) failed on the parent and passed on "
                f"HEAD ({', '.join(formatted[:5])})."
            ),
            targets=target_tuple,
            red_tests=formatted,
        )
    collection_errors, collection_passes = _correlated_collection_errors(
        head_run, parent_run
    )
    if collection_errors:
        errors = tuple(
            f"{name}: {msg.splitlines()[0]}" if msg else name
            for _, name, msg in collection_errors
        )
        return RedGreenVerdict(
            outcome="pass",
            classification="red-green-collection",
            summary=(
                f"Red->green (weak): the parent {parent} failed only by "
                "collection/import error, so no assertion ran there, in modules "
                f"where {collection_passes} test(s) passed on HEAD "
                f"({'; '.join(errors[:3])})."
            ),
            targets=target_tuple,
            collection_errors=errors,
        )
    if parent_run.timed_out:
        return RedGreenVerdict(
            outcome="neutral",
            classification="parent-timeout",
            summary=(
                f"Neutral: changed tests timed out on the parent {parent} "
                "before any failure was recorded."
            ),
            targets=target_tuple,
        )
    if parent_run.exit_code not in (0, 1) and not parent_run.has_testcases:
        return RedGreenVerdict(
            outcome="neutral",
            classification="parent-error",
            summary=(
                f"Neutral: pytest stopped on the parent {parent} with exit "
                f"{parent_run.exit_code} before running any test (for example "
                "a conftest importing a name the fix adds): "
                f"{_stderr_tail(parent_run)}"
            ),
            targets=target_tuple,
        )
    parent_skips = head_run.passed & parent_run.skipped
    if parent_skips:
        formatted = tuple(_format_case(case) for case in sorted(parent_skips))
        return RedGreenVerdict(
            outcome="neutral",
            classification="parent-skipped",
            summary=(
                f"Neutral: {len(formatted)} changed test(s) passed on HEAD but "
                f"were skipped on the parent {parent}, so they never ran there "
                f"({', '.join(formatted[:5])})."
            ),
            targets=target_tuple,
        )
    if head_run.skipped:
        return RedGreenVerdict(
            outcome="neutral",
            classification="green-green-skipped",
            summary=(
                f"Neutral: {len(head_run.skipped)} changed test(s) were skipped "
                f"on this runner, and the {len(head_run.passed)} that ran also "
                f"passed on the parent {parent}."
            ),
            targets=target_tuple,
        )
    return RedGreenVerdict(
        outcome="fail",
        classification="green-green",
        summary=(
            f"PR closes {issues_phrase(bug_issues)} and changes product code, "
            f"but all {len(head_run.passed)} changed test(s) that passed on "
            f"HEAD also passed on the parent {parent}. {RECOVERY_HINT}"
        ),
        targets=target_tuple,
    )
