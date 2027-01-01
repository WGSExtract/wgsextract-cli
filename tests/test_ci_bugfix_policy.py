"""Tests for the bugfix red->green PR policy: closing refs, labels and API (#2290)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_bugfix_policy
from scripts.ci_bugfix_policy import (
    check_queued_bugfix,
    classify_pull_request,
    evaluate_policy,
    exemption_label_approved,
    find_bug_issues,
    gh_api_json,
    live_decision,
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


def test_2290_find_bug_issues_filters_non_bugs_and_prs() -> None:
    issues: dict[int, dict[str, Any]] = {
        10: {"labels": [{"name": "enhancement"}]},
        20: {"labels": [{"name": "Bug"}, {"name": "cli"}]},
        30: {
            "labels": [{"name": "bug"}],
            "pull_request": {"url": "https://example/30"},
        },
        50: {"labels": [{"name": "bug"}]},
    }
    assert find_bug_issues([50, 10, 20, 30, 20], issues.__getitem__) == (20, 50)


@pytest.mark.parametrize(
    ("draft", "bugs", "labels", "reason", "approved", "status"),
    [
        (True, [10], [], "", False, "skip-draft"),
        (False, [], [], "", False, "not-applicable"),
        (False, [10], [], "GUI-only fix", False, "run"),
        (False, [10], ["no-regression-test"], "", True, "error-missing-reason"),
        (
            False,
            [10],
            ["no-regression-test"],
            "GUI-only fix",
            False,
            "error-unapproved-exemption",
        ),
        (False, [10], ["NO-REGRESSION-TEST"], "GUI-only fix", True, "exempt"),
    ],
)
def test_2290_evaluate_policy(
    draft: bool,
    bugs: list[int],
    labels: list[str],
    reason: str,
    approved: bool,
    status: str,
) -> None:
    decision = evaluate_policy(
        is_draft=draft,
        pr_body=f"Fixes #10\nNo-regression-test: {reason}",
        pr_labels=labels,
        bug_issues=bugs,
        exemption_approved=lambda: approved,
    )
    assert decision.status == status
    assert decision.required is (status == "run")
    assert decision.reason == (reason if status == "exempt" else None)
    assert bool(decision.error) is status.startswith("error-")


def test_3265_unapproved_exemption_explains_owner_account_delegation() -> None:
    decision = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10\nNo-regression-test: unsupported test harness",
        pr_labels=["no-regression-test"],
        bug_issues=[10],
        exemption_approved=lambda: False,
    )
    assert decision.status == "error-unapproved-exemption"
    assert "Only the 'theontho' account may apply" in decision.error
    assert "After documenting the evidence" in decision.error
    assert "owner or an owner-account agent" in decision.error


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([], False),
        ([("labeled", "theontho")], True),
        ([("labeled", "theontho"), ("unlabeled", "theontho")], False),
        (
            [("labeled", "theontho"), ("unlabeled", "editor"), ("labeled", "editor")],
            False,
        ),
    ],
)
def test_2290_exemption_requires_latest_application_by_owner(
    events: list[tuple[str, str]], expected: bool
) -> None:
    pages = [
        [
            {
                "event": event,
                "label": {"name": "no-regression-test"},
                "actor": {"login": actor},
            }
        ]
        for event, actor in events
    ]
    assert exemption_label_approved(pages) is expected


def test_2290_classify_pull_request_skips_issue_api_when_no_closing_refs() -> None:
    def unexpected_call(*_args: object) -> Any:
        pytest.fail("Unexpected lookup for non-closing PR")

    decision = classify_pull_request(
        pr_number=99,
        repository=REPO,
        fetch_pr=lambda _n: {"body": "(AI): Part of #2290 (not closing)"},
        fetch_issue=unexpected_call,
        exemption_approved=unexpected_call,
    )
    assert decision.status == "not-applicable"


@pytest.mark.parametrize("pr", [{}, {"body": []}])
def test_2290_classify_rejects_missing_or_malformed_live_body(
    pr: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="Missing or invalid body"):
        classify_pull_request(
            pr_number=99,
            repository=REPO,
            fetch_pr=lambda _n: pr,
            fetch_issue=lambda _n: {},
            exemption_approved=lambda: False,
        )


@pytest.mark.parametrize("issue", [{}, {"labels": ["bug"]}, {"labels": [{}]}])
def test_2290_find_bug_issues_fails_closed_without_valid_labels(
    issue: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="GitHub label"):
        find_bug_issues([10], lambda _n: issue)


@pytest.mark.parametrize("status", ["403 Forbidden", "404 Not Found", "410 Gone"])
def test_2290_gh_api_json_fails_closed_on_issue_lookup_error(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def failed(*_args: object, **_kwargs: object) -> None:
        raise subprocess.CalledProcessError(
            1, ["gh", "api"], stderr=f"gh: {status} (HTTP {status[:3]})"
        )

    monkeypatch.setattr("scripts.ci_bugfix_policy.subprocess.run", failed)
    with pytest.raises(RuntimeError, match=status[:3]):
        gh_api_json("repos/o/r/issues/1")


def test_2290_gh_api_json_retries_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = {"labels": [{"name": "bug"}]}
    attempts = iter([502, 200])
    delays: list[int] = []

    def request(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if next(attempts) == 502:
            raise subprocess.CalledProcessError(
                1, args, stderr="gh: Bad Gateway (HTTP 502)"
            )
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(response))

    monkeypatch.setattr(ci_bugfix_policy.subprocess, "run", request)
    monkeypatch.setattr(ci_bugfix_policy, "sleep", delays.append)
    assert gh_api_json("repos/o/r/issues/1") == response
    assert delays == [1]


def _closing_issue_pages(*nodes: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "data": {
                "repository": {
                    "pullRequest": {"closingIssuesReferences": {"nodes": list(nodes)}}
                }
            }
        }
    ]


def test_2290_live_decision_checks_sidebar_closing_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"number": 42, "draft": False}}), encoding="utf-8"
    )
    responses = {
        "graphql": _closing_issue_pages(
            {"number": 99, "repository": {"nameWithOwner": REPO}},
            {"number": 123, "repository": {"nameWithOwner": "other/repo"}},
        ),
        f"repos/{REPO}/pulls/42": {"body": "Part of #99", "labels": []},
        f"repos/{REPO}/issues/99": {"labels": [{"name": "bug"}]},
    }
    monkeypatch.setattr(
        ci_bugfix_policy, "gh_api_json", lambda path, *_, **_kwargs: responses[path]
    )
    decision = live_decision(event, REPO)
    assert (decision.status, decision.bug_issues) == ("run", (99,))


@pytest.mark.parametrize(
    ("live_body", "queued_message", "proof", "status"),
    [
        ("Part of #99", "Title", "none", "not-applicable"),
        ("Fixes #99", "Title", "none", "blocked"),
        ("Part of #99", "Title\n\nFixes #99", "advisory", "blocked"),
        ("Part of #99", "Title\n\nFixes #99", "skipped", "blocked"),
        ("Part of #99", "Title\n\nFixes #99", "failed-required", "blocked"),
        ("Part of #99", "Title\n\nFixes #99", "required", "run"),
        ("Part of #99", "Fixes #99", "required-after-502", "run"),
        ("Fixes #99\nNo-regression-test: GUI-only fix", "Title", "exempt", "exempt"),
    ],
)
def test_2290_check_queued_bugfix_requires_exact_head_replay_or_exemption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_body: str,
    queued_message: str,
    proof: str,
    status: str,
) -> None:
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "merge_group": {
                    "head_ref": "refs/heads/gh-readonly-queue/main/pr-42-test"
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ci_bugfix_policy, "queue_message", lambda *_: queued_message)

    head_sha = "a" * 40
    current_pr = {
        "headRefOid": head_sha,
        "headRefName": "fix",
        "headRepository": {"nameWithOwner": REPO},
        "isDraft": False,
        "createdAt": "2026-12-08T10:00:00Z",
        "timelineItems": {"nodes": [{"createdAt": "2026-12-08T11:00:00Z"}]},
    }
    run = {
        "id": 100,
        "path": ".github/workflows/pr_ci.yml",
        "event": "pull_request",
        "head_sha": head_sha,
        "display_title": "PR area checks / ready_for_review / ready",
        "created_at": "2026-12-08T11:00:01Z",
        "pull_requests": [{"number": 42}],
        "status": "completed",
        "conclusion": "success",
    }
    delays: list[int] = []

    def request(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert status not in {"not-applicable", "exempt"}
        if args[2] == "graphql":
            assert "number=42" in args
            result: object = {"data": {"repository": {"pullRequest": current_pr}}}
        else:
            assert (
                args[-1]
                == f"repos/{REPO}/actions/runs?head_sha={head_sha}&per_page=100"
            )
            if proof == "required-after-502" and not delays:
                raise subprocess.CalledProcessError(
                    1, args, stderr="gh: Bad Gateway (HTTP 502)"
                )
            result = [{"workflow_runs": [] if proof == "none" else [run]}]
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))

    monkeypatch.setattr(ci_bugfix_policy.subprocess, "run", request)
    monkeypatch.setattr(ci_bugfix_policy, "sleep", delays.append)
    responses = {
        "graphql": _closing_issue_pages(),
        f"repos/{REPO}/pulls/42": {
            "body": live_body,
            "labels": [{"name": "no-regression-test"}] if proof == "exempt" else [],
        },
        f"repos/{REPO}/issues/99": {"labels": [{"name": "bug"}]},
        f"repos/{REPO}/issues/42/events": [
            [
                {
                    "event": "labeled",
                    "label": {"name": "no-regression-test"},
                    "actor": {"login": "theontho"},
                }
            ]
        ],
        f"repos/{REPO}/actions/runs/100/jobs?filter=latest&per_page=100": [
            {
                "jobs": [
                    {
                        "name": "required",
                        "conclusion": "failure"
                        if proof == "failed-required"
                        else "success",
                    },
                    {
                        "name": "Bugfix red-green",
                        "conclusion": "success",
                        "steps": [
                            {
                                "name": "Check bugfix red-green policy and changed tests"
                                if proof == "advisory"
                                else "Require changed test targets",
                                "conclusion": "success",
                            },
                            {
                                "name": "Verify changed tests fail on the parent and pass on head",
                                "conclusion": "skipped"
                                if proof == "skipped"
                                else "success",
                            },
                        ],
                    },
                ]
            }
        ],
    }
    monkeypatch.setattr(
        ci_bugfix_policy, "gh_api_json", lambda path, *_, **_kwargs: responses[path]
    )
    if status == "blocked":
        with pytest.raises(
            ValueError, match="current head has no successful required bugfix replay"
        ):
            check_queued_bugfix(event, REPO)
    else:
        assert check_queued_bugfix(event, REPO).status == status
    assert delays == ([1] if proof == "required-after-502" else [])
