"""Tests for the bugfix red->green PR policy: closing refs, labels and API (#2290)."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from scripts.ci_bugfix_policy import (
    classify_pull_request,
    evaluate_policy,
    find_bug_issues,
    gh_api_json,
    parse_closing_issues,
    parse_no_regression_reason,
)

CI_POLICY = True

REPO = "WGSExtract/wgsextract-cli"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Fixes #123", [123]),
        ("closes: #42", [42]),
        ("(AI): Resolves #99 (crash on empty BAM)", [99]),
        ("Fix #10, closed #20 and fixed #10", [10, 20]),
        ("Closes wgsextract/wgsextract-cli#55", [55]),
        ("Resolved https://github.com/WGSExtract/wgsextract-cli/issues/77", [77]),
        ("Closes other-org/other-repo#88", []),
        ("Fixes https://github.com/other-org/other-repo/issues/88", []),
        ("(AI): Part of #2290\nRefs #100\nSee #101\nRelated to #102", []),
        ("bug-fixes #12\nunfixes #13\nFixes #0\nCloses #123abc", []),
        (
            "<!-- Fixes #1 -->\n"
            "`Closes #2`\n"
            "```md\nResolves #3\n```\n"
            "~~~\nFixes #4\n~~~\n"
            "Fixes #5\n",
            [5],
        ),
        ("(Closes #64).", [64]),
    ],
)
def test_2290_parse_closing_issues(body: str, expected: list[int]) -> None:
    assert parse_closing_issues(body, REPO) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("No-regression-test: docs-only wording fix", "docs-only wording fix"),
        (
            "- **No-regression-test:** Windows `.bat` installer only",
            "Windows `.bat` installer only",
        ),
        (
            "no-regression-test:   untestable on Linux runner  ",
            "untestable on Linux runner",
        ),
        ("No-regression-test: ", None),
        ("No-regression-test: TBD", None),
        ("No-regression-test: N/A", None),
        ("No-regression-test: -----", None),
        ("No-regression-test: fix", None),
        ("<!-- No-regression-test: hidden comment -->", None),
        ("```\nNo-regression-test: example in fenced block\n```", None),
        ("No escape hatch here", None),
    ],
)
def test_2290_parse_no_regression_reason(body: str, expected: str | None) -> None:
    assert parse_no_regression_reason(body) == expected


def test_2290_find_bug_issues_filters_non_bugs_prs_and_missing() -> None:
    issues: dict[int, dict[str, Any] | None] = {
        10: {"labels": [{"name": "enhancement"}]},
        20: {"labels": [{"name": "Bug"}, {"name": "cli"}]},
        30: {
            "labels": [{"name": "bug"}],
            "pull_request": {"url": "https://example/30"},
        },
        40: None,
        50: {"labels": [{"name": "bug"}]},
    }
    assert find_bug_issues([50, 10, 20, 30, 40, 20], issues.__getitem__) == (20, 50)


def test_2290_evaluate_policy_covers_draft_exempt_error_and_run() -> None:
    draft = evaluate_policy(
        is_draft=True,
        pr_body="Fixes #10",
        pr_labels=[],
        bug_issues=[10],
    )
    assert draft.status == "skip-draft"
    assert not draft.required

    non_bug = evaluate_policy(
        is_draft=False,
        pr_body="Closes #10",
        pr_labels=[],
        bug_issues=[],
    )
    assert non_bug.status == "not-applicable"
    assert not non_bug.required

    exempt = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10\nNo-regression-test: Windows batch installer only",
        pr_labels=["no-regression-test"],
        bug_issues=[10],
    )
    assert exempt.status == "exempt"
    assert not exempt.required
    assert exempt.reason == "Windows batch installer only"

    missing_reason = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10",
        pr_labels=["NO-REGRESSION-TEST"],
        bug_issues=[10],
    )
    assert missing_reason.status == "error-missing-reason"
    assert missing_reason.required
    assert (
        missing_reason.error and "No-regression-test: <reason>" in missing_reason.error
    )

    reason_without_label = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10\nNo-regression-test: trying to skip without label",
        pr_labels=[],
        bug_issues=[10],
    )
    assert reason_without_label.status == "run"
    assert reason_without_label.required
    assert reason_without_label.should_run_tests


def test_2290_classify_pull_request_skips_issue_api_when_no_closing_refs() -> None:
    issue_calls: list[int] = []

    def fetch_issue(number: int) -> dict[str, Any] | None:
        issue_calls.append(number)
        return {"labels": [{"name": "bug"}]}

    decision = classify_pull_request(
        pr_number=99,
        event_draft=False,
        repository=REPO,
        fetch_pr=lambda _n: {
            "draft": False,
            "body": "(AI): Part of #2290 (not closing)",
            "labels": [],
        },
        fetch_issue=fetch_issue,
    )
    assert decision.status == "not-applicable"
    assert issue_calls == []


def test_2290_classify_pull_request_honors_live_draft_status() -> None:
    pr_calls: list[int] = []

    def fetch_pr(number: int) -> dict[str, Any]:
        pr_calls.append(number)
        return {}

    decision = classify_pull_request(
        pr_number=101,
        event_draft=True,
        repository=REPO,
        fetch_pr=fetch_pr,
        fetch_issue=lambda _n: None,
    )
    assert decision.status == "skip-draft"
    assert pr_calls == []

    live_draft = classify_pull_request(
        pr_number=102,
        event_draft=False,
        repository=REPO,
        fetch_pr=lambda _n: {"draft": True, "body": "Fixes #1", "labels": []},
        fetch_issue=lambda _n: {"labels": [{"name": "bug"}]},
    )
    assert live_draft.status == "skip-draft"


def test_2290_classify_pull_request_skips_api_when_event_body_closes_nothing() -> None:
    pr_calls: list[int] = []

    def fetch_pr(number: int) -> dict[str, Any]:
        pr_calls.append(number)
        return {"draft": False, "body": "Fixes #1", "labels": []}

    decision = classify_pull_request(
        pr_number=103,
        event_draft=False,
        repository=REPO,
        fetch_pr=fetch_pr,
        fetch_issue=lambda _n: {"labels": [{"name": "bug"}]},
        event_body="(AI): Part of #2290",
    )
    assert decision.status == "not-applicable"
    assert pr_calls == []

    closing = classify_pull_request(
        pr_number=104,
        event_draft=False,
        repository=REPO,
        fetch_pr=fetch_pr,
        fetch_issue=lambda _n: {"labels": [{"name": "bug"}]},
        event_body="Fixes #1",
    )
    assert closing.status == "run"
    assert pr_calls == [104]


@pytest.mark.parametrize("status", ["404 Not Found", "410 Gone"])
def test_2290_gh_api_json_treats_missing_and_deleted_issues_alike(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def gone(*_args: object, **_kwargs: object) -> None:
        raise subprocess.CalledProcessError(
            1, ["gh", "api"], stderr=f"gh: {status} (HTTP {status[:3]})"
        )

    monkeypatch.setattr("scripts.ci_bugfix_policy.subprocess.run", gone)
    assert gh_api_json("repos/o/r/issues/1", allow_missing=True) is None
    with pytest.raises(RuntimeError, match=status[:3]):
        gh_api_json("repos/o/r/issues/1")
