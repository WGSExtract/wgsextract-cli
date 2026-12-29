"""Negative selector coverage receipts and measured-zero reporting (#2845)."""

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_impact_backstop as backstop
from scripts.ci_efficiency_report import selector_escape_figures, stamp
from scripts.ci_github import GitHub

CI_POLICY = True
TEST = "tests/test_alpha.py"
CASE = TEST + "::test_a"
BASE, HEAD, TREE, PR_HEAD = (c * 40 for c in "abcd")


def selection(*, included: bool = True, mode: str = "symbol") -> dict[str, Any]:
    return {
        "schema": 2,
        "run_id": 9,
        "attempt": 1,
        "pr_head": PR_HEAD,
        "tested_git_tree": TREE,
        "run_outcome": "success",
        "gate_mode": mode,
        "effective_selected": [TEST] if included else [],
        "legacy_selected": [TEST],
    }


def receipt(*, included: bool = True, case: str = CASE) -> dict[str, Any]:
    return {
        "schema": 1,
        "test": TEST,
        "case": case,
        "signature": "AssertionError",
        "baseline": BASE,
        "nightly_head": HEAD,
        "commit": HEAD,
        "first_bad_tree": TREE,
        "pr_head": PR_HEAD,
        "pr": 4,
        "pr_run": 9,
        "reproduced": True,
        "selector_mode": "symbol",
        "included": included,
        "selection_receipt": selection(included=included),
    }


@pytest.mark.parametrize(
    ("included", "expected"),
    [(True, "verified-non-escape"), (False, "confirmed-escape")],
)
def test_negative_coverage_emits_matching_selection_receipt(
    monkeypatch: pytest.MonkeyPatch,
    included: bool,
    expected: str,
) -> None:
    monkeypatch.setattr(backstop, "git", lambda *_: TREE)
    monkeypatch.setattr(
        backstop,
        "matching_receipts",
        lambda *_: iter([(4, TREE, PR_HEAD, {"id": 9}, selection(included=included))]),
    )
    evidence = backstop.negative_coverage(
        GitHub("owner/repo"), Path(), HEAD, TEST, CASE, "AssertionError", BASE, HEAD
    )
    assert evidence["status"] == expected
    assert backstop.coverage_verdict(evidence) == expected
    assert evidence["selection_receipt"] == selection(included=included)
    assert evidence["included"] is included
    assert evidence["first_bad_tree"] == TREE
    assert evidence["case"] == CASE


@pytest.mark.parametrize(
    "field",
    ["pr_head", "tested_git_tree", "run_id", "run_outcome", "gate_mode", "schema"],
)
def test_coverage_verdict_rejects_mismatched_selection(field: str) -> None:
    evidence = receipt()
    evidence["selection_receipt"][field] = "unknown"
    assert backstop.coverage_verdict(evidence) == "unresolved"


@pytest.mark.parametrize(
    ("signature", "included"),
    [
        (None, True),
        (None, False),
        ("", True),
        ("  ", True),
        (42, True),
        (["AssertionError"], True),
    ],
)
def test_coverage_verdict_requires_failure_signature(
    signature: Any, included: bool
) -> None:
    evidence = receipt(included=included)
    if signature is None:
        del evidence["signature"]
    else:
        evidence["signature"] = signature
    assert backstop.coverage_verdict(evidence) == "unresolved"


def test_legacy_fallback_is_non_escape_only_when_file_included() -> None:
    evidence = receipt()
    evidence["selector_mode"] = evidence["selection_receipt"]["gate_mode"] = "legacy"
    assert backstop.coverage_verdict(evidence) == "verified-non-escape"
    evidence["included"] = False
    evidence["selection_receipt"]["effective_selected"] = []
    assert backstop.coverage_verdict(evidence) == "unresolved"


def payload(receipts: list[dict[str, Any]], *, missed: bool = False) -> dict[str, Any]:
    return {
        "misses": [{"test": TEST, "commit": HEAD, "pr": 4, "pr_run": 9}]
        if missed
        else [],
        "escape_rate": {"observed_failures": 1, "attribution": "measured"},
        "coverage": {
            "schema": 1,
            "failures": {TEST: [CASE, TEST + "::test_b"]},
            "receipts": receipts,
        },
    }


@pytest.mark.parametrize(
    "evidence", ["missing", "mixed", "covered", "escape", "checkpoint"]
)
def test_weekly_and_publish_require_all_cases_for_measured_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    evidence: str,
) -> None:
    receipts = [] if evidence == "missing" else [receipt()]
    if evidence in {"covered", "escape", "checkpoint"}:
        receipts.append(receipt(included=evidence != "escape", case=TEST + "::test_b"))
    report = payload(receipts, missed=evidence == "escape")
    if evidence == "checkpoint":
        report["escape_rate"]["attribution"] = "partial"
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))

    class Issues:
        def __init__(self, _gh: GitHub) -> None:
            pass

        def issue(self, *_args: str) -> None:
            pass

    monkeypatch.setattr(backstop, "IssueReports", Issues)
    stats = backstop.publish(GitHub("owner/repo"), 7, path)
    assert stats is not None
    assert stats["attribution"] == (
        "measured" if evidence in {"covered", "escape"} else "partial"
    )
    assert stats["trip_kill_switch"] is (evidence == "escape")
    body = "\n".join(
        selector_escape_figures(
            [
                {
                    "repository": "owner/repo",
                    "run": {"id": 7, "created_at": "2026-12-15"},
                    "payload": report,
                }
            ],
            stamp("2026-12-14T00:00:00Z"),
            stamp("2026-12-21T00:00:00Z"),
        )
    )
    expected = (
        "100.00% | measured:"
        if evidence == "escape"
        else (
            "0.00% | measured:"
            if evidence == "covered"
            else "at least 0.00% | partial:"
        )
    )
    assert expected in body
    assert backstop.coverage_files(report)[TEST] == (
        "confirmed-escape"
        if evidence == "escape"
        else "verified-non-escape"
        if evidence in {"covered", "checkpoint"}
        else "unresolved"
    )


@pytest.mark.parametrize("included", [True, False, None])
def test_investigate_records_coverage_not_just_first_bad_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    included: bool | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / TEST).write_text("def test_a(): assert False\n")
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<testsuite><testcase classname="tests.test_alpha" name="test_a">'
        '<failure message="AssertionError">E assert False</failure>'
        "</testcase></testsuite>"
    )
    monkeypatch.setattr(
        backstop,
        "git",
        lambda _root, *args: (
            HEAD
            if args == ("rev-parse", "HEAD")
            else TREE
            if args[0] == "rev-parse"
            else HEAD
        ),
    )
    monkeypatch.setattr(backstop, "green_nightly", lambda *_: BASE)
    monkeypatch.setattr(
        backstop, "replay", lambda _r, _w, sha, *_: "pass" if sha == BASE else "fail"
    )
    monkeypatch.setattr(
        backstop,
        "matching_receipts",
        lambda *_: iter(
            []
            if included is None
            else [(4, TREE, PR_HEAD, {"id": 9}, selection(included=included))]
        ),
    )
    path = tmp_path / "out/report.json"
    stats = backstop.investigate(GitHub("owner/repo"), junit, 7, path)
    report = json.loads(path.read_text())
    assert stats["attribution"] == ("partial" if included is None else "measured")
    assert stats["confirmed_misses"] == int(included is False)
    assert backstop.complete_coverage(
        report, 1, {TEST} if included is False else set()
    ) is (included is not None)
    assert report["coverage"]["receipts"][0]["reproduced"] is True


@pytest.mark.parametrize("state", ["complete", "unresolved", "checkpoint"])
def test_weekly_mixed_files_require_complete_receipts(state: str) -> None:
    unresolved = state == "unresolved"
    escape = receipt(included=False)
    non_escape = receipt()
    second_test = "tests/test_beta.py"
    non_escape.update(test=second_test, case=second_test + "::test_b")
    non_escape["selection_receipt"]["effective_selected"] = [second_test]
    non_escape["selection_receipt"]["legacy_selected"] = [second_test]
    report = payload([escape, non_escape], missed=True)
    report["coverage"]["failures"] = {
        TEST: [CASE],
        second_test: [second_test + "::test_b"],
    }
    if unresolved:
        report["coverage"]["failures"]["tests/test_gamma.py"] = [
            "tests/test_gamma.py::test_c"
        ]
    report["escape_rate"]["observed_failures"] = 3 if unresolved else 2
    report["escape_rate"]["attribution"] = (
        "measured" if state == "complete" else "partial"
    )
    body = "\n".join(
        selector_escape_figures(
            [
                {
                    "repository": "owner/repo",
                    "run": {"id": 7, "created_at": "2026-12-15"},
                    "payload": report,
                }
            ],
            stamp("2026-12-14T00:00:00Z"),
            stamp("2026-12-21T00:00:00Z"),
        )
    )
    assert (
        "at least 33.33% | partial:"
        if unresolved
        else "at least 50.00% | partial:"
        if state == "checkpoint"
        else "50.00% | measured:"
    ) in body
    assert backstop.coverage_files(report)[second_test] == "verified-non-escape"


def test_confirmed_file_can_have_an_unresolved_case_without_receipt_link() -> None:
    evidence = receipt(included=False)
    unresolved = {
        "schema": 1,
        "test": TEST,
        "case": TEST + "::test_b",
        "status": "unresolved",
    }
    report = payload([evidence, unresolved], missed=True)
    assert backstop.complete_coverage(report, 1, {TEST})
    body = "\n".join(
        selector_escape_figures(
            [
                {
                    "repository": "owner/repo",
                    "run": {"id": 7, "created_at": "2026-12-15"},
                    "payload": report,
                }
            ],
            stamp("2026-12-14T00:00:00Z"),
            stamp("2026-12-21T00:00:00Z"),
        )
    )
    assert "100.00% | measured:" in body
    assert body.count("Selector coverage [PR selection receipt 9]") == 1


def test_receipt_download_is_bounded(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        GitHub,
        "api",
        lambda *a: {"artifacts": [{"expired": False, "size_in_bytes": 100, "id": 8}]},
    )

    def stalled(command, **kwargs):
        assert kwargs.get("timeout") is not None
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", stalled)
    assert backstop.receipt_from_run(GitHub("owner/repo"), 1) == {}


def test_empty_failures_do_not_query_github(tmp_path, monkeypatch):
    junit = tmp_path / "empty.xml"
    junit.write_text("<testsuite/>")
    monkeypatch.chdir(tmp_path)

    def unavailable(*args):
        raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr(backstop, "green_nightly", unavailable)
    monkeypatch.setattr(backstop, "git", unavailable)
    stats = backstop.investigate(
        GitHub("owner/repo"), junit, 1, tmp_path / "report.json"
    )
    assert stats["observed_failures"] == 0
