"""Verdict rules of the bugfix red->green PR check (#2290)."""

from __future__ import annotations

import json
from collections.abc import Set
from pathlib import Path

import pytest

from scripts import ci_bugfix_gui
from scripts.ci_bugfix_gui import parse_node_report, run_gui_tests
from scripts.ci_bugfix_verdict import (
    ReplayRunResult,
    combine_test_runs,
    evaluate_red_green,
    parse_junit,
)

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


def test_2290_parse_junit_excludes_xdist_worker_crash_from_red_and_fails_as_parent_error(
    tmp_path: Path,
) -> None:
    from scripts.ci_bugfix_verdict import parse_junit_runner_errors

    report = tmp_path / "crash.xml"
    report.write_text(
        "<testsuite>"
        '<testcase classname="tests.test_ok" name="test_ok"/>'
        '<testcase classname="tests.test_crash0" name="test_boom">'
        '<error message="failed on setup with &quot;worker &#x27;gw0&#x27; crashed while running &#x27;tests/test_crash0.py::test_boom&#x27;&quot;">'
        "worker 'gw0' crashed while running 'tests/test_crash0.py::test_boom'"
        "</error></testcase>"
        "</testsuite>",
        encoding="utf-8",
    )
    passed, failed, skipped, collection_errors = parse_junit(report)
    assert passed == {("tests.test_ok", "test_ok")}
    assert not failed
    assert not skipped
    assert not collection_errors

    runner_errors = parse_junit_runner_errors(
        report,
        stdout="[gw0] node down: Not properly terminated\n",
    )
    assert len(runner_errors) == 2
    assert any("crashed while running" in err for err in runner_errors)
    assert "[gw0] node down: Not properly terminated" in runner_errors

    # Truncated/interrupted JUnit XML must not raise ParseError and must still scan stdout/stderr.
    truncated = tmp_path / "truncated.xml"
    truncated.write_text("<testsuite><testcase name='x'", encoding="utf-8")
    truncated_errors = parse_junit_runner_errors(
        truncated,
        stderr="[gw1] node down: Not properly terminated\n",
    )
    assert any("truncated or unreadable JUnit XML" in err for err in truncated_errors)
    assert "[gw1] node down: Not properly terminated" in truncated_errors

    head = _run(
        passed={("tests.test_ok", "test_ok"), ("tests.test_crash0", "test_boom")}
    )
    parent = ReplayRunResult(
        passed=passed,
        failed=failed,
        skipped=skipped,
        collection_errors=collection_errors,
        exit_code=1,
        timed_out=False,
        runner_errors=runner_errors,
    )
    verdict = evaluate_red_green(
        head,
        parent,
        targets=["tests/test_crash0.py", "tests/test_ok.py"],
        parent_sha=PARENT_SHA,
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "parent-error")
    assert verdict.red_tests == ()

    # A crashed parent worker must still return parent-error even alongside a failing sibling.
    mixed_head = _run(
        passed={
            ("tests.test_ok", "test_ok"),
            ("tests.test_sib", "test_sib"),
            ("tests.test_crash0", "test_boom"),
        }
    )
    mixed_parent = ReplayRunResult(
        passed=passed,
        failed=frozenset({("tests.test_sib", "test_sib")}),
        skipped=skipped,
        collection_errors=collection_errors,
        exit_code=1,
        timed_out=False,
        runner_errors=runner_errors,
    )
    mixed_verdict = evaluate_red_green(
        mixed_head,
        mixed_parent,
        targets=["tests/test_crash0.py", "tests/test_sib.py", "tests/test_ok.py"],
        parent_sha=PARENT_SHA,
    )
    assert (mixed_verdict.outcome, mixed_verdict.classification) == (
        "fail",
        "parent-error",
    )
    assert mixed_verdict.red_tests == ()

    crashed_head = ReplayRunResult(
        passed=passed,
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=1,
        timed_out=False,
        runner_errors=runner_errors,
    )
    assert not crashed_head.passed_cleanly
    head_verdict = evaluate_red_green(
        crashed_head, None, targets=["tests/test_crash0.py"], parent_sha=PARENT_SHA
    )
    assert (head_verdict.outcome, head_verdict.classification) == (
        "fail",
        "head-failed",
    )


def _run(
    *,
    passed: Set[tuple[str, str]] = frozenset(),
    skipped: Set[tuple[str, str]] = frozenset(),
    collection_errors: tuple[tuple[str, str, str], ...] = (),
) -> ReplayRunResult:
    return ReplayRunResult(
        passed=frozenset(passed),
        failed=frozenset(),
        skipped=frozenset(skipped),
        collection_errors=collection_errors,
        exit_code=1 if collection_errors else 0,
        timed_out=False,
    )


def test_2290_evaluate_red_green_parent_timeout_fails() -> None:
    head = ReplayRunResult(
        passed=frozenset({("tests.test_x", "test_a")}),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=0,
        timed_out=False,
    )
    parent = ReplayRunResult(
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
    head = ReplayRunResult(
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


@pytest.mark.parametrize(
    ("parent_status", "parent_name", "classification"),
    [
        ("fail", "button works", "red-green"),
        ("fail", "different button", "green-green"),
        ("error", "load failure", "red-green-collection"),
        ("timeout", "button works", "parent-timeout"),
        ("skip", "button works", "parent-skipped"),
    ],
)
def test_2607_evaluate_red_green_matches_named_browser_failure_not_runner_failure(
    parent_status: str, parent_name: str, classification: str
) -> None:
    def run(status: str, name: str, exit_code: int) -> ReplayRunResult:
        return parse_node_report(
            json.dumps(
                {
                    "file": "tests/feature.browser.mjs",
                    "name": name,
                    "line": 8,
                    "column": 1,
                    "status": status,
                    "message": "diagnostic",
                }
            ),
            "",
            exit_code,
            False,
        )

    verdict = evaluate_red_green(
        run("pass", "button works", 0),
        run(parent_status, parent_name, 0 if parent_status == "skip" else 1),
        targets=["/".join(("gui", "next", "tests", "feature.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert verdict.classification == classification


def test_2607_combine_test_runs_does_not_hide_node_runner_failure() -> None:
    head = combine_test_runs(
        [
            _run(passed={("tests.test_calc", "test_add")}),
            parse_node_report("", "runner failed", 1, False),
            parse_node_report("", "no tests", 5, False),
        ]
    )
    verdict = evaluate_red_green(head, None, targets=[], parent_sha=PARENT_SHA)
    assert verdict.classification == "head-failed"


def test_2607_run_gui_tests_enforces_shared_per_side_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    invoked: list[tuple[list[str], float]] = []

    def fake_monotonic() -> float:
        return now[0]

    def fake_run_node(
        _tree: Path,
        _side: str,
        targets: dict[str, list[ci_bugfix_gui.GuiTestCase]],
        _options: tuple[str, ...],
        timeout: float,
    ) -> ReplayRunResult:
        invoked.append((list(targets), timeout))
        now[0] += 70.0
        return ReplayRunResult(
            passed=frozenset(),
            failed=frozenset(),
            skipped=frozenset(),
            collection_errors=(),
            exit_code=0,
            timed_out=False,
        )

    monkeypatch.setattr(ci_bugfix_gui.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(ci_bugfix_gui, "_run_node", fake_run_node)
    gui_tests = "/".join(("gui", "next", "tests"))
    runs = run_gui_tests(
        tmp_path,
        "parent",
        {
            f"{gui_tests}/a.test.ts": [{"name": "unit", "line": 1, "column": 1}],
            f"{gui_tests}/b.browser.mjs": [{"name": "b1", "line": 1, "column": 1}],
            f"{gui_tests}/c.browser.mjs": [{"name": "c1", "line": 1, "column": 1}],
        },
        timeout=120.0,
        runtime=ci_bugfix_gui.NodeTestRuntime(),
    )
    assert invoked == [
        ([f"{gui_tests}/a.test.ts"], 120.0),
        ([f"{gui_tests}/b.browser.mjs"], 50.0),
    ]
    combined = combine_test_runs(runs)
    assert combined.timed_out is True
    assert "c.browser.mjs" in combined.stderr


def _node_record(
    ancestry: list[dict[str, object]],
    status: str,
    *,
    file: str = "tests/nested.browser.mjs",
) -> str:
    outer = ancestry[0]
    leaf = ancestry[-1]
    return json.dumps(
        {
            "file": file,
            "name": " :: ".join(str(frame["name"]) for frame in ancestry),
            "line": leaf["line"],
            "column": leaf["column"],
            "outer_name": outer["name"],
            "outer_line": outer["line"],
            "outer_column": outer["column"],
            "ancestry": ancestry,
            "file_level": False,
            "status": status,
            "message": "",
        }
    )


def test_2607_parse_node_report_uses_structured_ancestry_and_rejects_ambiguity() -> (
    None
):
    outer = {"name": "outer", "line": 4, "column": 1}
    first_check = [outer, {"name": "check", "line": 5, "column": 11}]
    second_check = [outer, {"name": "check", "line": 6, "column": 11}]
    head = parse_node_report(
        "\n".join([_node_record(first_check, "pass"), _node_record([outer], "pass")]),
        "",
        0,
        False,
    )
    parent = parse_node_report(
        "\n".join(
            [_node_record(first_check, "pass"), _node_record(second_check, "fail")]
        ),
        "",
        1,
        False,
    )
    verdict = evaluate_red_green(
        head,
        parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert not verdict.passed
    assert verdict.classification == "green-green"

    # Duplicate invocations at identical structured ancestry fail closed.
    dup_parent = parse_node_report(
        "\n".join(
            [_node_record(first_check, "pass"), _node_record(first_check, "fail")]
        ),
        "",
        1,
        False,
    )
    dup_verdict = evaluate_red_green(
        head,
        dup_parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert not dup_verdict.passed
    assert dup_verdict.classification == "green-green"
    assert "ambiguous" in dup_verdict.summary


def test_2607_evaluate_red_green_invalidates_descendants_of_skipped_ancestor() -> None:
    outer = {"name": "outer", "line": 4, "column": 1}
    child = [outer, {"name": "child", "line": 5, "column": 11}]
    head = parse_node_report(
        "\n".join([_node_record(child, "pass"), _node_record([outer], "skip")]),
        "",
        0,
        False,
    )
    parent = parse_node_report(_node_record(child, "fail"), "", 1, False)
    assert not head.passed_cleanly
    verdict = evaluate_red_green(
        head,
        parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert not verdict.passed
    assert verdict.classification == "no-head-passes"


def test_2607_parse_node_report_marks_duplicate_container_ancestry_ambiguous() -> None:
    outer = {
        "file": "tests/nested.browser.mjs",
        "name": "outer",
        "line": 4,
        "column": 1,
    }
    mid = [
        outer,
        {"file": "tests/nested.browser.mjs", "name": "mid", "line": 6, "column": 11},
    ]
    leaf = [
        *mid,
        {"file": "tests/nested.browser.mjs", "name": "leaf", "line": 8, "column": 15},
    ]
    other = [
        *mid,
        {"file": "tests/nested.browser.mjs", "name": "other", "line": 10, "column": 15},
    ]
    head = parse_node_report(
        "\n".join(
            [
                _node_record(leaf, "pass"),
                _node_record(mid, "pass"),
                _node_record([outer], "pass"),
            ]
        ),
        "",
        0,
        False,
    )
    # One container failure record + its leaf failure still verifies red->green.
    single_parent = parse_node_report(
        "\n".join(
            [
                _node_record(leaf, "fail"),
                _node_record(mid, "container"),
                _node_record([outer], "container"),
            ]
        ),
        "",
        1,
        False,
    )
    single_verdict = evaluate_red_green(
        head,
        single_parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert single_verdict.passed
    assert single_verdict.classification == "red-green"

    # A repeated container (subtestsFailed + pass) invalidates descendants under mid.
    dup_parent = parse_node_report(
        "\n".join(
            [
                _node_record(leaf, "fail"),
                _node_record(mid, "container"),
                _node_record(other, "pass"),
                _node_record(mid, "pass"),
                _node_record([outer], "container"),
            ]
        ),
        "",
        1,
        False,
    )
    dup_verdict = evaluate_red_green(
        head,
        dup_parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert not dup_verdict.passed
    assert dup_verdict.classification == "green-green"
    assert "ambiguous" in dup_verdict.summary


def test_2607_parse_node_report_preserves_per_frame_file_identity() -> None:
    outer = {
        "file": "tests/nested.browser.mjs",
        "name": "outer",
        "line": 4,
        "column": 1,
    }
    helper_a = [
        outer,
        {"file": "tests/helper-a.mjs", "name": "check", "line": 3, "column": 11},
    ]
    helper_b = [
        outer,
        {"file": "tests/helper-b.mjs", "name": "check", "line": 3, "column": 11},
    ]
    eligible = {("tests/nested.browser.mjs.4:1", "outer")}
    head = parse_node_report(
        "\n".join(
            [
                _node_record(helper_b, "pass"),
                _node_record([outer], "pass"),
            ]
        ),
        "",
        0,
        False,
        eligible=eligible,
    )
    parent = parse_node_report(
        "\n".join(
            [
                _node_record(helper_a, "fail"),
                _node_record([outer], "container"),
            ]
        ),
        "",
        1,
        False,
        eligible=eligible,
    )
    verdict = evaluate_red_green(
        head,
        parent,
        targets=["/".join(("gui", "next", "tests", "nested.browser.mjs"))],
        parent_sha=PARENT_SHA,
    )
    assert not verdict.passed
    assert verdict.classification == "green-green"


def test_2709_head_failed_verdict_includes_failure_and_output_diagnostics() -> None:
    failed_head = ReplayRunResult(
        passed=frozenset(),
        failed=frozenset({("tests.test_calc", "test_cases")}),
        skipped=frozenset(),
        collection_errors=(("", "tests.test_broken", "ImportError: no demo"),),
        exit_code=2,
        timed_out=False,
        stdout="FAILED tests/test_calc.py::test_cases",
        stderr="ERROR: unrecognized arguments: --bogus",
    )
    verdict = evaluate_red_green(
        failed_head,
        None,
        targets=["tests/test_calc.py"],
        parent_sha=PARENT_SHA,
    )
    assert verdict.classification == "head-failed"
    assert "tests.test_calc::test_cases" in verdict.summary
    assert "ImportError: no demo" in verdict.summary
    assert "unrecognized arguments: --bogus" in verdict.summary

    timed_out_head = ReplayRunResult(
        passed=frozenset(),
        failed=frozenset(),
        skipped=frozenset(),
        collection_errors=(),
        exit_code=-1,
        timed_out=True,
        stderr="collecting tests...",
    )
    timeout_verdict = evaluate_red_green(
        timed_out_head,
        None,
        targets=["tests/test_calc.py"],
        parent_sha=PARENT_SHA,
    )
    assert timeout_verdict.classification == "head-failed"
    assert "collecting tests..." in timeout_verdict.summary
