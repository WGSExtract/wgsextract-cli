"""Replay lost-runner, lost-upstream, and unstarted-job failure handling."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from scripts.ci_failures import Observer
from scripts.ci_github import Evidence
from scripts.ci_policy import classify, retryable
from tests.test_ci_failures import ReplayGitHub, ledger_comments, passed_job, recorded


class InstallLabReplay(ReplayGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.run = recorded("lost_upstream_run")
        self.jobs = {1: recorded("lost_upstream_jobs")["jobs"]}
        self.evidence_by_job = {
            131964780747: Evidence(
                failures="\n".join(
                    item["message"]
                    for item in recorded("lost_upstream_annotations")
                    if item["annotation_level"] == "failure"
                ),
                log=recorded("lost_upstream_errors")["log"],
            ),
            132035104536: Evidence(
                failures="\n".join(
                    item["message"]
                    for item in recorded("lost_upstream_annotations_attempt_2")
                    if item["annotation_level"] == "failure"
                ),
            ),
        }

    def evidence(self, job: dict[str, Any]) -> Evidence:
        if int(job["id"]) in self.evidence_by_job:
            return self.evidence_by_job[int(job["id"])]
        return super().evidence(job)


def test_770_missing_artifact_from_lost_upstream_reruns_the_whole_run_twice() -> None:
    api = InstallLabReplay()
    assert Observer(api).process(api.run) == 0
    assert api.rerun_scopes == ["rerun"]
    assert {131947396559, 131964780747} <= set(api.retried)
    audit = ledger_comments(api)[0]
    assert audit.count("lost runner") == 2
    assert "tauri-macos-arm64" in audit
    assert not any(issue["title"].startswith("main is red:") for issue in api.issues)

    api.run["run_attempt"] = 2
    api.jobs[2] = recorded("lost_upstream_jobs_attempt_2")["jobs"]
    Observer(api).process(api.run)
    # The producer never got a runner, so it has two retries (#2371).
    assert api.rerun_scopes == ["rerun", "rerun"]

    api.run["run_attempt"] = 3
    api.jobs[3] = [
        dict(job, id=job["id"] + 1, run_attempt=3) for job in copy.deepcopy(api.jobs[2])
    ]
    api.evidence_by_job[132035104537] = api.evidence_by_job[132035104536]
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun", "rerun"]


def test_unrelated_test_failure_is_not_hidden_by_a_lost_artifact_producer() -> None:
    api = InstallLabReplay()
    api.jobs[1].append(recorded("test_failure"))
    Observer(api).process(api.run)
    assert api.retried == []
    assert any(issue["title"].startswith("main is red:") for issue in api.issues)


def test_missing_different_artifact_is_not_blindly_treated_as_runner_loss() -> None:
    api = InstallLabReplay()
    evidence = api.evidence_by_job[131964780747]
    api.evidence_by_job[131964780747] = Evidence(
        failures=evidence.failures.replace("tauri-macos-arm64", "different-artifact"),
        log=evidence.log,
    )
    Observer(api).process(api.run)
    assert api.retried == []


def test_artifact_error_in_a_non_download_step_is_not_promoted() -> None:
    api = InstallLabReplay()
    consumer = next(job for job in api.jobs[1] if job["id"] == 131964780747)
    next(step for step in consumer["steps"] if step["conclusion"] == "failure")[
        "name"
    ] = "Run native tests"
    Observer(api).process(api.run)
    assert api.retried == []


def test_repeated_consumer_failures_do_not_spend_the_unretried_root_budget() -> None:
    api = InstallLabReplay()
    api.run["run_attempt"] = 2
    api.jobs[2] = [
        job
        for job in recorded("lost_upstream_jobs_attempt_2")["jobs"]
        if job["name"] != "app-build / Tauri (tauri-macos-arm64)"
    ]
    root = next(job for job in api.jobs[1] if job["id"] == 131947396559)
    api.jobs[2].append(copy.deepcopy(root))
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]
    assert 131947396559 in api.retried
    assert 132035104536 in api.retried


def test_a_successful_producer_is_not_an_infrastructure_excuse() -> None:
    api = InstallLabReplay()
    root = next(job for job in api.jobs[1] if job["id"] == 131947396559)
    root.update(
        conclusion="success", steps=[{"name": "Build", "conclusion": "success"}]
    )
    Observer(api).process(api.run)
    assert api.retried == []


def test_main_lost_dependency_does_not_quarantine_an_unrelated_pr_failure() -> None:
    api = InstallLabReplay()
    api.main = copy.deepcopy(api.run)
    api.main_jobs = copy.deepcopy(api.jobs[1])
    api.run.update(
        id=100,
        head_branch="feature",
        event="pull_request",
        pull_requests=[{"number": 123}],
    )
    api.jobs[1] = [job for job in api.jobs[1] if job["id"] == 131964780747]
    assert Observer(api).process(api.run) == 0
    assert "ci-red-main" not in api.labels


def test_cancelled_download_consumer_cannot_restart_deliberately_cancelled_run() -> (
    None
):
    api = InstallLabReplay()
    api.run["conclusion"] = "cancelled"
    consumer = next(job for job in api.jobs[1] if job["id"] == 131964780747)
    consumer["conclusion"] = "cancelled"
    next(step for step in consumer["steps"] if step["conclusion"] == "failure")[
        "conclusion"
    ] = "cancelled"
    Observer(api).process(api.run)
    assert api.retried == []


def windows_loss(
    *,
    keep_macos_loss: bool = False,
    windows_runner_assigned: bool = False,
) -> InstallLabReplay:
    api = InstallLabReplay()
    jobs = {job["name"]: job for job in api.jobs[1]}
    if not keep_macos_loss:
        mac_producer = jobs["app-build / Tauri (tauri-macos-arm64)"]
        mac_producer.update(
            conclusion="success", steps=[{"name": "Build", "conclusion": "success"}]
        )
        mac_consumer = jobs["macos-app (tree)"]
        mac_consumer["conclusion"] = "success"
        for step in mac_consumer["steps"]:
            if step["conclusion"] == "failure":
                step["conclusion"] = "success"
    producer = jobs["app-build / Tauri (tauri-windows)"]
    if windows_runner_assigned:
        producer.update(conclusion="cancelled", steps=[])
    else:
        producer.update(conclusion="cancelled", steps=[], runner_id=0, runner_name="")
    consumer = jobs["windows-app (tree)"]
    consumer["conclusion"] = "failure"
    failed_number = next(
        step["number"]
        for step in consumer["steps"]
        if step["name"] == "Get the app built from this tree"
    )
    for step in consumer["steps"]:
        if step["name"] == "Get the app built from this tree":
            step["conclusion"] = "failure"
        elif step["number"] > failed_number and not step["name"].startswith(
            ("Upload evidence", "Post ")
        ):
            step["conclusion"] = "skipped"
    evidence = api.evidence_by_job[131964780747]
    api.evidence_by_job[int(consumer["id"])] = Evidence(
        failures=evidence.failures.replace("tauri-macos-arm64", "tauri-windows"),
        log=evidence.log.replace("tauri-macos-arm64", "tauri-windows"),
    )
    return api


def test_lost_windows_producer_and_app_consumer_are_recovered_together() -> None:
    api = windows_loss()
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]
    assert {131947396603, 131964780692} <= set(api.retried)
    assert not any(issue["title"].startswith("main is red:") for issue in api.issues)


def test_genuine_windows_judge_failure_is_not_hidden_by_lost_app_artifact() -> None:
    api = windows_loss()
    judge = next(job for job in api.jobs[1] if job["name"] == "windows-judge")
    judge["conclusion"] = "failure"
    next(
        step for step in judge["steps"] if step["name"] == "Judge the Windows evidence"
    )["conclusion"] = "failure"
    api.evidence_by_job[int(judge["id"])] = Evidence(
        failures="Process completed with exit code 1.",
        log="FAIL workload.help: installed CLI returned invalid output",
    )
    Observer(api).process(api.run)
    assert api.retried == []


def test_mixed_producer_consumer_retries_when_each_producer_is_within_budget() -> None:
    api = InstallLabReplay()
    win_producer_1 = next(
        job for job in api.jobs[1] if job["name"] == "app-build / Tauri (tauri-windows)"
    )
    win_producer_1.update(conclusion="skipped", steps=[])
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]

    attempt2 = windows_loss(keep_macos_loss=True, windows_runner_assigned=True)
    mac_evidence = attempt2.evidence_by_job[131964780747]
    win_evidence = attempt2.evidence_by_job[131964780692]
    mixed_evidence = Evidence(
        failures=f"{mac_evidence.failures}\n{win_evidence.failures}",
        log=f"{mac_evidence.log}\n{win_evidence.log}",
    )
    api.run["run_attempt"] = 2
    api.jobs[2] = [
        dict(job, id=job["id"] + 1, run_attempt=2)
        for job in copy.deepcopy(attempt2.jobs[1])
    ]
    api.evidence_by_job[131964780748] = mac_evidence
    api.evidence_by_job[131964780693] = mixed_evidence
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun", "rerun"]
    assert {131947396560, 131947396604, 131964780693} <= set(api.retried)


def test_exhausted_assigned_runner_producer_blocks_mixed_consumer_retry() -> None:
    api = windows_loss(keep_macos_loss=True, windows_runner_assigned=True)
    mac_evidence = api.evidence_by_job[131964780747]
    win_evidence = api.evidence_by_job[131964780692]
    mixed_evidence = Evidence(
        failures=f"{mac_evidence.failures}\n{win_evidence.failures}",
        log=f"{mac_evidence.log}\n{win_evidence.log}",
    )
    api.evidence_by_job[131964780692] = mixed_evidence
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]

    api.run["run_attempt"] = 2
    api.jobs[2] = [
        dict(job, id=job["id"] + 1, run_attempt=2) for job in copy.deepcopy(api.jobs[1])
    ]
    api.evidence_by_job[131964780748] = mac_evidence
    api.evidence_by_job[131964780693] = mixed_evidence
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]


def test_carried_forward_success_is_not_new_recovery_evidence() -> None:
    api = ReplayGitHub()
    api.run.update(run_attempt=2, conclusion="success")
    passed = passed_job()
    passed.update(id=passed["id"] + 1, run_attempt=2)
    api.jobs[2] = [passed]
    Observer(api).process(api.run)
    bug = api.issues[0]
    api.api("PATCH", f"issues/{bug['number']}", {"state": "closed"})
    api.run["run_attempt"] = 3
    api.jobs[3] = [copy.deepcopy(passed)]
    Observer(api).process(api.run)
    assert bug["state"] == "closed"


def test_required_summary_and_lost_artifact_cascade_do_not_block_each_other() -> None:
    api = InstallLabReplay()
    api.run.update(
        id=100,
        name="PR area checks / synchronize / ready",
        path=".github/workflows/pr_ci.yml",
        head_branch="feature",
        event="pull_request",
        pull_requests=[{"number": 123}],
    )
    for job in api.jobs[1]:
        job["name"] = "install / " + job["name"]
    gate = dict(recorded("test_failure"), id=999999999, name="required")
    api.jobs[1].append(gate)
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]
    assert {131947396559, 131964780747} <= set(api.retried)
    assert str(gate["id"]) not in ledger_comments(api)[0]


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
