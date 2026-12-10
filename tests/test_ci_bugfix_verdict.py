"""Verdict rules of the bugfix red->green PR check (#2290)."""

from __future__ import annotations

from collections.abc import Set

import pytest

from scripts.ci_bugfix_verdict import PytestRunResult, evaluate_red_green, product_paths

CI_POLICY = True

PARENT_SHA = "a" * 40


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


def test_2290_evaluate_red_green_parent_timeout_is_neutral() -> None:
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
    assert (verdict.outcome, verdict.classification) == ("neutral", "parent-timeout")


# Prefixes that aren't top-level directories keep the test-input scanner
# (scripts/ci_test_dependencies.py) from treating these paths as test inputs.
@pytest.mark.parametrize(
    ("paths", "product"),
    [
        (["app/tests/test_example.py", "app/docs/example.md"], []),
        (["desktop/tests/example.test.mjs", "desktop/devdocs/example.md"], []),
        (["installer/tests/example.c"], []),
        (
            ["example_installer.bat", "app/tests/test_example.py"],
            ["example_installer.bat"],
        ),
        (["tools/test_example.py"], ["tools/test_example.py"]),
        (["app/docs/data/example.json"], ["app/docs/data/example.json"]),
    ],
)
def test_2290_product_paths_ignore_tests_and_markdown(
    paths: list[str], product: list[str]
) -> None:
    assert product_paths(paths) == product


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
        "neutral",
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
        "pass",
        "red-green-collection",
    )
    assert "where 1 test(s) passed on HEAD" in verdict.summary
    assert verdict.collection_errors == ("tests.test_ab: collection failure",)


def test_2290_evaluate_red_green_parent_skip_of_head_pass_is_neutral() -> None:
    head = _run(passed={("tests.test_calc", "test_add")})
    parent = _run(skipped={("tests.test_calc", "test_add")})
    verdict = evaluate_red_green(
        head, parent, targets=["tests/test_calc.py"], parent_sha=PARENT_SHA
    )
    assert (verdict.outcome, verdict.classification) == ("neutral", "parent-skipped")
    assert "tests.test_calc::test_add" in verdict.summary


def test_2290_evaluate_red_green_head_timeout_is_neutral_only_when_widened() -> None:
    head = PytestRunResult(
        passed=frozenset(),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=-1,
        timed_out=True,
    )
    widened = evaluate_red_green(
        head, None, targets=["tests/test_x.py"], parent_sha=PARENT_SHA, widened=True
    )
    assert (widened.outcome, widened.classification) == ("neutral", "head-timeout")
    assert "budget exceeded" in widened.summary
    direct = evaluate_red_green(
        head, None, targets=["tests/test_x.py::test_a"], parent_sha=PARENT_SHA
    )
    assert (direct.outcome, direct.classification) == ("fail", "head-failed")
