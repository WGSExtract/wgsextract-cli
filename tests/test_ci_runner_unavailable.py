"""Hosted jobs cancelled before GitHub assigned a runner (#2371)."""

from __future__ import annotations

from typing import Any

import pytest

from scripts.ci_failures import Observer
from scripts.ci_github import Evidence
from scripts.ci_policy import classify, retryable
from tests.test_ci_failures import ReplayGitHub, ledger_comments, recorded


def gui_macos_queue_timeout(**fields: Any) -> dict[str, Any]:
    """Job 146857565024's API identity: cancelled at its 15-minute job timeout
    while still queued, with no runner and no steps."""
    job = dict(
        recorded("lost_runner"),
        name="GUI test (macos-latest)",
        runner_id=0,
        runner_name="",
    )
    job.update(fields)
    return job


@pytest.mark.parametrize(
    ("job", "classification", "unavailable"),
    [
        (gui_macos_queue_timeout(), "lost runner", True),
        (gui_macos_queue_timeout(runner_name=None), "lost runner", True),
        (
            gui_macos_queue_timeout(runner_id=1000101210, runner_name="GitHub Actions"),
            "lost runner",
            False,
        ),
        (
            gui_macos_queue_timeout(
                runner_id=0,
                runner_name="",
                steps=[{"name": "Run tests", "conclusion": "cancelled"}],
            ),
            "test failure",
            False,
        ),
        (
            gui_macos_queue_timeout(
                conclusion="failure",
                runner_id=1000101210,
                runner_name="GitHub Actions",
                steps=[{"name": "Run tests", "conclusion": "failure"}],
            ),
            "test failure",
            False,
        ),
    ],
    ids=[
        "no-runner-zero-steps",
        "null-runner-zero-steps",
        "assigned-runner-zero-steps",
        "cancelled-after-steps",
        "ordinary-failure",
    ],
)
def test_runner_unavailable_requires_cancelled_zero_steps_and_no_runner(
    job: dict[str, Any], classification: str, unavailable: bool
) -> None:
    failure = classify(job, Evidence())
    assert failure.classification == classification
    assert failure.runner_unavailable is unavailable


def test_trimmed_record_without_runner_identity_keeps_the_one_retry_budget() -> None:
    failure = classify(recorded("lost_runner"), Evidence())
    assert failure.classification == "lost runner"
    assert failure.runner_unavailable is False


@pytest.mark.parametrize(
    ("job", "budget"),
    [
        (gui_macos_queue_timeout(), 2),
        (
            gui_macos_queue_timeout(runner_id=1000101210, runner_name="GitHub Actions"),
            1,
        ),
        (
            gui_macos_queue_timeout(
                steps=[{"name": "Run tests", "conclusion": "cancelled"}]
            ),
            0,
        ),
        (
            gui_macos_queue_timeout(
                conclusion="failure",
                runner_id=1000101210,
                runner_name="GitHub Actions",
                steps=[{"name": "Run tests", "conclusion": "failure"}],
            ),
            0,
        ),
    ],
    ids=["no-runner", "assigned-runner", "cancelled-after-steps", "ordinary-failure"],
)
def test_retry_budget_by_runner_assignment(job: dict[str, Any], budget: int) -> None:
    failure = classify(job, Evidence())
    for executions in range(1, 4):
        failure.executions = executions
        assert retryable(failure, rerun_tests=False) is (executions <= budget)


def test_2371_gui_macos_queue_timeout_is_retried_twice_then_left_alone() -> None:
    api = ReplayGitHub()
    api.run.update(name="GUI CI", path=".github/workflows/gui-ci.yml")
    api.run["conclusion"] = "cancelled"
    job = gui_macos_queue_timeout()
    retried = []
    for attempt in (1, 2):
        api.run["run_attempt"] = attempt
        api.jobs[attempt] = [dict(job, id=job["id"] + attempt, run_attempt=attempt)]
        Observer(api).process(api.run)
        retried.append(job["id"] + attempt)
        assert api.retried == retried
    api.run["run_attempt"] = 3
    api.jobs[3] = [dict(job, id=job["id"] + 3, run_attempt=3)]
    Observer(api).process(api.run)
    assert api.retried == retried
    audits = ledger_comments(api)
    assert len(audits) == 2
    assert all("&quot;runner_unavailable&quot;: true" in audit for audit in audits)


def test_2371_queue_timeout_beside_a_real_failure_is_not_retried() -> None:
    api = ReplayGitHub()
    api.jobs[1] = [gui_macos_queue_timeout(), recorded("test_failure")]
    api.run["conclusion"] = "failure"
    Observer(api).process(api.run)
    assert api.retried == []


def test_2371_queue_timeout_on_a_drafted_pr_is_not_retried() -> None:
    api = ReplayGitHub()
    api.jobs[1] = [gui_macos_queue_timeout()]
    api.run["conclusion"] = "cancelled"
    api.pr_draft = True
    Observer(api).process(api.run)
    assert api.retried == []
