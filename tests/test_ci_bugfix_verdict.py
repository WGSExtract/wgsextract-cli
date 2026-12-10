"""Verdict rules of the bugfix red->green PR check (#2290)."""

from __future__ import annotations

from collections.abc import Set
from pathlib import Path

from scripts.ci_bugfix_verdict import PytestRunResult, evaluate_red_green, parse_junit

CI_POLICY = True

PARENT_SHA = "a" * 40


def test_2290_parse_junit_keeps_fixture_errors_that_mention_collection(
    tmp_path: Path,
) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(
        '<testsuite><testcase classname="tests.test_pool" name="test_pool">'
        '<error message="failed on setup with &quot;RuntimeError: empty collection&quot;"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    _, failed, _, collection_errors = parse_junit(report)
    assert failed == {("tests.test_pool", "test_pool")}
    assert not collection_errors


def _run(
    *,
    passed: Set[tuple[str, str]] = frozenset(),
    skipped: Set[tuple[str, str]] = frozenset(),
    collection_errors: tuple[tuple[str, str, str], ...] = (),
) -> PytestRunResult:
    return PytestRunResult(
        passed=frozenset(passed),
        failed=frozenset(),
        skipped=frozenset(skipped),
        collection_errors=collection_errors,
        exit_code=1 if collection_errors else 0,
        timed_out=False,
    )


def test_2290_evaluate_red_green_parent_timeout_fails() -> None:
    head = PytestRunResult(
        passed=frozenset({("tests.test_x", "test_a")}),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=0,
        timed_out=False,
    )
    parent = PytestRunResult(
        passed=frozenset(),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=-1,
        timed_out=True,
    )
    verdict = evaluate_red_green(
        head, parent, targets=["tests/test_x.py"], parent_sha="a" * 40
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "parent-timeout")


def test_2290_evaluate_red_green_needs_collection_error_in_a_head_passing_module() -> (
    None
):
    head = _run(
        passed={("tests.test_calc", "test_add"), ("tests.test_ab.TestB", "test_b")},
        skipped={("tests.test_optional", "test_tool")},
    )
    unrelated = _run(
        passed={("tests.test_calc", "test_add"), ("tests.test_ab.TestB", "test_b")},
        collection_errors=(
            ("", "tests.test_optional", "collection failure"),
            ("", "tests.test_a", "collection failure"),
        ),
    )
    verdict = evaluate_red_green(
        head, unrelated, targets=["tests"], parent_sha=PARENT_SHA
    )
    assert (verdict.outcome, verdict.classification) == (
        "fail",
        "green-green-skipped",
    )

    correlated = _run(
        passed={("tests.test_calc", "test_add")},
        collection_errors=(("", "tests.test_ab", "collection failure"),),
    )
    verdict = evaluate_red_green(
        head, correlated, targets=["tests"], parent_sha=PARENT_SHA
    )
    assert (verdict.outcome, verdict.classification) == (
        "fail",
        "red-green-collection",
    )
    assert "where 1 test(s) passed on HEAD" in verdict.summary
    assert verdict.collection_errors == ("tests.test_ab: collection failure",)


def test_2290_evaluate_red_green_parent_skip_of_head_pass_fails() -> None:
    head = _run(passed={("tests.test_calc", "test_add")})
    parent = _run(skipped={("tests.test_calc", "test_add")})
    verdict = evaluate_red_green(
        head, parent, targets=["tests/test_calc.py"], parent_sha=PARENT_SHA
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "parent-skipped")
    assert "tests.test_calc::test_add" in verdict.summary


def test_2290_evaluate_red_green_head_timeout_fails() -> None:
    head = PytestRunResult(
        passed=frozenset(),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=-1,
        timed_out=True,
    )
    verdict = evaluate_red_green(
        head, None, targets=["tests/test_x.py"], parent_sha=PARENT_SHA
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "head-failed")
