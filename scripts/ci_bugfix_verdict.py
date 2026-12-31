"""Verdict rules for the bugfix red->green check (#2290).

`parent` is the commit the changed tests are replayed on: the merge-base of
`--base` and `--head`. In CI, `--base HEAD^1` on the merge commit makes it the
current tip of the PR's base branch.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from scripts.ci_bugfix_policy import EXEMPT_LABEL, issues_phrase

CaseKey = tuple[str, ...]

# Path parts that mark a test directory in any language (tests/, gui/app/tests/,
# packaging/windows/tests/).
TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
TEST_FILE_SUFFIXES = (".test.mjs", ".test.js", ".test.ts", ".spec.ts", ".spec.js")
STDERR_TAIL_LINES = 5
# A Go test binary died, so none of its failures are evidence.
GO_STOPPED = "test binary stopped before its tests finished"
# A test failed some other way than an assertion in its own body, for example with
# an AttributeError for a name the fix adds.
NOT_AN_ASSERTION = "no assertion failed in the test body"
# JUnit property from scripts/ci_bugfix_pytest_plugin.py: for each failure, whether
# the test's own body, not its setup or product code, failed an assertion.
BODY_ASSERTION = "bugfix-body-assertion"
PYTEST_IMPORT_ERROR_RE = re.compile(
    r'^(?:failed on (?:setup|teardown) with ")?'
    r'(?:ImportError|ModuleNotFoundError)(?=:|"$|$)'
)
# Synthetic JUnit <error> emitted by pytest-xdist when a worker process dies.
XDIST_WORKER_CRASH_RE = re.compile(
    r'^(?:failed on (?:setup|teardown) with ")?'
    r"(?:worker '[^']+' crashed while running '|(?:\[[^\]]+\]\s+)?node down:\s*)"
)
XDIST_OUTPUT_CRASH_RE = re.compile(
    r"^(?:\[[^\]]+\]\s+node down:\s*.+|"
    r"worker \S+ crashed and worker restarting disabled|"
    r"maximum crashed workers reached:\s*.+)$",
    re.MULTILINE,
)

VerdictClass = Literal[
    "red-green",
    "red-green-collection",
    "no-tests",
    "no-head-passes",
    "green-green-skipped",
    "parent-skipped",
    "parent-timeout",
    "parent-error",
    "green-green",
    "head-failed",
]
VerdictOutcome = Literal["pass", "fail"]
RECOVERY_HINT = (
    "Add or strengthen a test that reproduces the bug on the parent. "
    "For an unsupported or untestable fix, follow the exemption procedure in "
    "docs/ci_routing.md#bugfix-redgreen-check-2290-2607. After documented good-faith "
    "best effort, record concrete attempts, why no meaningful red is available, "
    "alternate validation and limitations, and a 'No-regression-test: <reason>' "
    "line in the PR body. The owner or an owner-account agent may then apply "
    f"'{EXEMPT_LABEL}' without individual owner sign-off before re-running all checks. "
    "Do not use it to dismiss failures or because of cost alone; keep testable "
    "fixes in a separate PR and retain all other gates."
)


def _is_under_any(case: CaseKey, prefixes: Iterable[CaseKey]) -> bool:
    return any(
        len(prefix) <= len(case) and case[: len(prefix)] == prefix
        for prefix in prefixes
    )


@dataclass(frozen=True)
class ReplayRunResult:
    passed: frozenset[CaseKey]
    failed: frozenset[CaseKey]
    skipped: frozenset[CaseKey]
    collection_errors: tuple[tuple[str, str, str], ...]
    exit_code: int
    timed_out: bool
    stdout: str = ""
    stderr: str = ""
    ambiguous: frozenset[CaseKey] = frozenset()
    runner_errors: tuple[str, ...] = ()

    @property
    def clean_passed(self) -> frozenset[CaseKey]:
        invalid = self.skipped | self.ambiguous
        if not invalid:
            return self.passed
        return frozenset(
            case for case in self.passed if not _is_under_any(case, invalid)
        )

    @property
    def clean_failed(self) -> frozenset[CaseKey]:
        invalid = self.skipped | self.ambiguous
        if not invalid:
            return self.failed
        return frozenset(
            case for case in self.failed if not _is_under_any(case, invalid)
        )

    @property
    def passed_cleanly(self) -> bool:
        return not (
            self.timed_out
            or self.collection_errors
            or self.failed
            or self.runner_errors
            or self.exit_code not in (0, 5)
            or not self.clean_passed
        )

    @property
    def has_testcases(self) -> bool:
        return bool(
            self.passed
            or self.failed
            or self.skipped
            or self.ambiguous
            or self.collection_errors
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


def combine_test_runs(runs: Sequence[ReplayRunResult]) -> ReplayRunResult:
    if len(runs) == 1:
        return runs[0]
    return ReplayRunResult(
        passed=frozenset().union(*(run.passed for run in runs)),
        failed=frozenset().union(*(run.failed for run in runs)),
        skipped=frozenset().union(*(run.skipped for run in runs)),
        collection_errors=tuple(
            error for run in runs for error in run.collection_errors
        ),
        exit_code=next(
            (run.exit_code for run in runs if run.exit_code not in (0, 5)),
            max((run.exit_code for run in runs), default=0),
        ),
        timed_out=any(run.timed_out for run in runs),
        stdout="\n".join(run.stdout for run in runs if run.stdout),
        stderr="\n".join(run.stderr for run in runs if run.stderr),
        ambiguous=frozenset().union(*(run.ambiguous for run in runs)),
        runner_errors=tuple(error for run in runs for error in run.runner_errors),
    )


def no_supported_tests_verdict(
    paths: Sequence[str], bug_issues: Sequence[int]
) -> RedGreenVerdict:
    other_tests = [
        path for path in paths if is_test_path(path) and not path.endswith(".py")
    ]
    if other_tests:
        detail = (
            "only unsupported test files changed ("
            + ", ".join(other_tests[:3])
            + (", ..." if len(other_tests) > 3 else "")
            + "); this runner checks Python, GUI, packaging and Go daemon tests"
        )
    else:
        detail = (
            "no test under tests/, gui/next/tests/, gui/app/tests/, daemon/ or a "
            "supported tool test folder changed"
        )
    return RedGreenVerdict(
        outcome="fail",
        classification="no-tests",
        summary=f"PR closes {issues_phrase(bug_issues)}, but {detail}.",
    )


def parse_junit(
    junit_path: Path,
    *,
    call_only: bool = False,
    assertions_only: bool = False,
) -> tuple[
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    tuple[tuple[str, str, str], ...],
]:
    if not junit_path.is_file():
        return frozenset(), frozenset(), frozenset(), ()
    try:
        root = ET.parse(junit_path).getroot()
    except (ET.ParseError, OSError):
        return frozenset(), frozenset(), frozenset(), ()
    passed: set[tuple[str, str]] = set()
    failed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    collection_errors: list[tuple[str, str, str]] = []
    for case in root.iter("testcase"):
        classname = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        key = (classname, name)
        problem = case.find("error")
        if problem is None:
            problem = case.find("failure")
        if problem is not None:
            message = problem.attrib.get("message", "") or (problem.text or "")
            # Synthetic xdist worker-crash reports must never count as red assertions.
            if problem.tag == "error" and XDIST_WORKER_CRASH_RE.match(message):
                continue
            # Pytest reports test-body exceptions as failures and fixture
            # exceptions as errors; neither may turn a missing import into red.
            if problem.tag == "error" and call_only and message != "collection failure":
                # Unchanged fixtures can call a reconstructed helper from any
                # module, so only call-phase failures count across this replay.
                collection_errors.append(
                    (classname, name, f"same-file setup/teardown: {message.strip()}")
                )
            elif (
                problem.tag == "error" and message == "collection failure"
            ) or PYTEST_IMPORT_ERROR_RE.match(message):
                collection_errors.append((classname, name, message.strip()))
            elif assertions_only and (
                problem.tag == "error"
                # A crash in one subtest can make a later assertion fail.
                or {
                    item.get("value")
                    for item in case.iter("property")
                    if item.get("name") == BODY_ASSERTION
                }
                != {"true"}
            ):
                collection_errors.append(
                    (classname, name, f"{NOT_AN_ASSERTION}: {message.strip()}")
                )
            else:
                failed.add(key)
        elif case.find("skipped") is not None:
            skipped.add(key)
        else:
            passed.add(key)
    return (
        frozenset(passed),
        frozenset(failed),
        frozenset(skipped),
        tuple(collection_errors),
    )


def parse_junit_runner_errors(
    junit_path: Path,
    *,
    stdout: str = "",
    stderr: str = "",
) -> tuple[str, ...]:
    """Return deduplicated runner/worker crash diagnostics from JUnit XML or output."""
    errors: dict[str, None] = {}
    if junit_path.is_file():
        try:
            root = ET.parse(junit_path).getroot()
        except (OSError, ET.ParseError) as exc:
            errors[f"truncated or unreadable JUnit XML ({junit_path.name}): {exc}"] = (
                None
            )
        else:
            for case in root.iter("testcase"):
                problem = case.find("error")
                if problem is None:
                    continue
                message = (
                    problem.attrib.get("message", "") or (problem.text or "")
                ).strip()
                if XDIST_WORKER_CRASH_RE.match(message):
                    errors[message.splitlines()[0]] = None
    output = f"{stdout}\n{stderr}".strip()
    if output:
        for match in XDIST_OUTPUT_CRASH_RE.finditer(output):
            errors[match.group(0).strip()] = None
    return tuple(errors)


def _format_case(case: CaseKey) -> str:
    if not case:
        return ""
    classname = case[0]
    name = " :: ".join(case[1::2])
    return f"{classname}::{name}" if classname else name


def _case_id(case: CaseKey) -> str:
    return ".".join(part for part in case if part)


def _correlated_collection_errors(
    head_run: ReplayRunResult, parent_run: ReplayRunResult
) -> tuple[tuple[tuple[str, str, str], ...], int]:
    """Return parent collection errors covering a HEAD pass, and those passes.

    Collection errors use the module or file as the prefix of case IDs.
    """
    head_ids = [_case_id(case) for case in head_run.clean_passed]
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


def _stderr_tail(run: ReplayRunResult) -> str:
    text = (run.stderr or run.stdout).strip()
    lines = [line for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-STDERR_TAIL_LINES:]) or "no output"


def evaluate_red_green(
    head_run: ReplayRunResult,
    parent_run: ReplayRunResult | None,
    *,
    targets: Sequence[str],
    parent_sha: str,
    bug_issues: Sequence[int] = (),
) -> RedGreenVerdict:
    """Require a matching test case that failed on the parent and passed on HEAD."""
    target_tuple = tuple(targets)
    parent = parent_sha[:12]
    if head_run.timed_out:
        tail = _stderr_tail(head_run)
        detail = f" ({tail})" if tail != "no output" else ""
        return RedGreenVerdict(
            outcome="fail",
            classification="head-failed",
            summary=f"Changed tests timed out on HEAD.{detail}",
            targets=target_tuple,
        )
    if (
        head_run.collection_errors
        or head_run.failed
        or head_run.runner_errors
        or head_run.exit_code not in (0, 5)
    ):
        details: list[str] = []
        if head_run.failed:
            names = ", ".join(
                _format_case(case) for case in sorted(head_run.failed)[:5]
            )
            details.append(f"failed: {names}")
        if head_run.collection_errors:
            error_summary = "; ".join(
                f"{name}: {msg.splitlines()[0]}" if msg else name
                for _, name, msg in head_run.collection_errors[:3]
            )
            details.append(f"collection errors: {error_summary}")
        if head_run.runner_errors:
            runner_summary = "; ".join(
                msg.splitlines()[0] for msg in head_run.runner_errors[:3] if msg
            )
            details.append(f"runner errors: {runner_summary}")
        tail = _stderr_tail(head_run)
        if tail != "no output":
            details.append(f"output: {tail}")
        suffix = f" [{'; '.join(details)}]" if details else ""
        runner_part = (
            f", runner_errors={len(head_run.runner_errors)}"
            if head_run.runner_errors
            else ""
        )
        return RedGreenVerdict(
            outcome="fail",
            classification="head-failed",
            summary=(
                "Changed tests did not pass cleanly on HEAD "
                f"(exit {head_run.exit_code}, failed={len(head_run.failed)}, "
                f"collection_errors={len(head_run.collection_errors)}{runner_part}).{suffix}"
            ),
            targets=target_tuple,
        )
    head_clean_passed = head_run.clean_passed
    if not head_clean_passed:
        if head_run.ambiguous and not head_run.skipped:
            summary = (
                f"all {len(head_run.ambiguous)} changed test(s) had ambiguous "
                "duplicate invocations on HEAD and could not be matched uniquely."
            )
        else:
            summary = (
                f"all {len(head_run.skipped)} changed test(s) were "
                "skipped or uncollected on this runner (for example "
                "Windows-only tests or tests needing tools not installed here)."
            )
        return RedGreenVerdict(
            outcome="fail",
            classification="no-head-passes",
            summary=summary,
            targets=target_tuple,
        )
    if parent_run is None:
        raise ValueError("A passing HEAD run needs a parent run to compare")
    if parent_run.runner_errors:
        detail = "; ".join(parent_run.runner_errors[:3])
        return RedGreenVerdict(
            outcome="fail",
            classification="parent-error",
            summary=(
                f"Tests crashed or stopped early on the parent {parent} "
                f"(exit {parent_run.exit_code}): {detail}"
            ),
            targets=target_tuple,
        )
    # A case (or descendant subtest) under a skipped/todo or ambiguous ancestor
    # on either side cannot supply red or green evidence.
    parent_clean_failed = parent_run.clean_failed
    red_cases = sorted(head_clean_passed & parent_clean_failed)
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
        if any(
            msg.startswith(("same-file setup/teardown:", GO_STOPPED, NOT_AN_ASSERTION))
            for _, _, msg in collection_errors
        ):
            return RedGreenVerdict(
                outcome="fail",
                classification="parent-error",
                summary=f"No matching test-body failure on parent {parent} ({'; '.join(errors[:3])}).",
                targets=target_tuple,
                collection_errors=errors,
            )
        return RedGreenVerdict(
            outcome="fail",
            classification="red-green-collection",
            summary=(
                f"Not verified: the parent {parent} failed only by "
                "collection/import/build error, so no assertion ran there, in modules "
                f"where {collection_passes} test(s) passed on HEAD "
                f"({'; '.join(errors[:3])})."
            ),
            targets=target_tuple,
            collection_errors=errors,
        )
    if parent_run.timed_out:
        return RedGreenVerdict(
            outcome="fail",
            classification="parent-timeout",
            summary=(
                f"changed tests timed out on the parent {parent} "
                "before any failure was recorded."
            ),
            targets=target_tuple,
        )
    if parent_run.exit_code != 0 and not parent_run.has_testcases:
        return RedGreenVerdict(
            outcome="fail",
            classification="parent-error",
            summary=(
                f"The test runner stopped on the parent {parent} with exit "
                f"{parent_run.exit_code} before running any test (for example "
                "a conftest importing a name the fix adds): "
                f"{_stderr_tail(parent_run)}"
            ),
            targets=target_tuple,
        )
    parent_skips = frozenset(
        case for case in head_clean_passed if _is_under_any(case, parent_run.skipped)
    )
    if parent_skips:
        formatted = tuple(_format_case(case) for case in sorted(parent_skips))
        return RedGreenVerdict(
            outcome="fail",
            classification="parent-skipped",
            summary=(
                f"{len(formatted)} changed test(s) passed on HEAD but "
                f"were skipped on the parent {parent}, so they never ran there "
                f"({', '.join(formatted[:5])})."
            ),
            targets=target_tuple,
        )
    if head_run.skipped:
        return RedGreenVerdict(
            outcome="fail",
            classification="green-green-skipped",
            summary=(
                f"{len(head_run.skipped)} changed test(s) were skipped "
                f"on this runner, and the {len(head_clean_passed)} that ran "
                f"cleanly produced no matching failure on the parent {parent}."
            ),
            targets=target_tuple,
        )
    if parent_clean_failed:
        unmatched = tuple(_format_case(case) for case in sorted(parent_clean_failed))
        return RedGreenVerdict(
            outcome="fail",
            classification="green-green",
            summary=(
                f"PR closes {issues_phrase(bug_issues)} "
                f"but no test that failed on the parent {parent} passed on "
                f"HEAD (parent-only failure(s): {', '.join(unmatched[:5])})."
            ),
            targets=target_tuple,
        )
    ambiguous = sorted(head_run.ambiguous | parent_run.ambiguous)
    if ambiguous:
        formatted = tuple(_format_case(case) for case in ambiguous)
        return RedGreenVerdict(
            outcome="fail",
            classification="green-green",
            summary=(
                f"PR closes {issues_phrase(bug_issues)} "
                f"but repeated test invocations made child identity ambiguous "
                f"({', '.join(formatted[:5])})."
            ),
            targets=target_tuple,
        )
    return RedGreenVerdict(
        outcome="fail",
        classification="green-green",
        summary=(
            f"PR closes {issues_phrase(bug_issues)} "
            f"but all {len(head_run.passed)} changed test(s) that passed on "
            f"HEAD also passed on the parent {parent}."
        ),
        targets=target_tuple,
    )
