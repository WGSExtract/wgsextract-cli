"""Observed API edge cases from the independent and Copilot reviews."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from test_ci_failures import ReplayGitHub, ledger_comments, passed_job, recorded

from scripts.ci_failures import Observer
from scripts.ci_github import Evidence
from scripts.ci_policy import classify
from scripts.ci_quarantine import Quarantine


@pytest.mark.parametrize(
    "quoted",
    [
        "The hosted runner lost communication with the server",
        "Connection reset by peer",
    ],
)
def test_test_tracebacks_cannot_turn_test_failures_into_infrastructure_retries(
    quoted: str,
) -> None:
    api = ReplayGitHub()
    api.evidence_text += "\nAssertionError: expected " + quoted
    Observer(api).process(api.run)
    assert api.retried == []


def test_successful_mirror_fallback_warning_cannot_hide_actual_test_failure_log() -> (
    None
):
    api = ReplayGitHub()
    api.use_transport = True
    api.annotations.append(
        {
            "annotation_level": "warning",
            "message": "Upstream package mirror unreachable; successfully using cached packages",
        }
    )
    Observer(api).process(api.run)
    assert api.retried == []
    Observer(api).process(api.run, rerun_tests=True)
    assert "test_a_resumed_chunked_realign" in ledger_comments(api)[0]
    assert "test failure" in ledger_comments(api)[0]


def test_cancelled_main_run_does_not_replace_last_conclusive_failure() -> None:
    api = ReplayGitHub()
    api.main = dict(
        api.run, id=201, head_branch="main", event="push", conclusion="cancelled"
    )
    api.last_completed_main = dict(api.main, id=200, conclusion="failure")
    api.main_jobs = [recorded("test_failure")]
    assert Observer(api).process(api.run, rerun_tests=True) == 2
    assert api.retried == []


def test_1492_nonlead_shard_matches_a_serial_red_main_failure() -> None:
    api = ReplayGitHub()
    api.run.update(
        name="PR area checks / synchronize / ready",
        path=".github/workflows/pr_ci.yml",
    )
    api.jobs[1][0]["name"] = "windows / test-windows / shard-2"
    api.annotation_text = ""
    api.evidence_text = "error: tools could not be loaded during collection"
    api.main = dict(
        api.run, id=200, name="CI Windows", head_branch="main", event="push"
    )
    api.main_by_workflow["windows_ci.yml"] = api.main
    api.main_jobs = copy.deepcopy(api.jobs[1])
    api.main_jobs[0]["name"] = "test-windows / all"
    assert Observer(api).process(api.run, rerun_tests=True) == 2
    assert api.retried == []
    assert "ci-red-main" in api.labels


def test_fork_recovery_cannot_create_global_flake_exemptions() -> None:
    api = ReplayGitHub()
    api.run.update(run_attempt=2, conclusion="success")
    api.run["head_repository"] = {"full_name": "untrusted/fork"}
    api.jobs[2] = [passed_job()]
    Observer(api).process(api.run)
    assert api.issues == []


def lint_failure(api: ReplayGitHub) -> None:
    api.evidence_text = "error: invalid import in scripts/tool.py:42"
    api.jobs[1][0]["name"] = "lint"
    for step in api.jobs[1][0]["steps"]:
        if step["conclusion"] == "failure":
            step["name"] = "Ruff check"


def test_non_pytest_main_failure_names_job_step_error_and_commit_in_bug() -> None:
    api = ReplayGitHub()
    lint_failure(api)
    api.run.update(head_branch="main", event="push", pull_requests=[])
    Observer(api).process(api.run)
    bug = api.issues[0]
    assert bug["title"].startswith("main is red:")
    assert "lint / Ruff check" in bug["body"]
    assert "invalid import" in bug["body"]
    assert api.run["head_sha"] in bug["body"]


@pytest.mark.parametrize("area_lint", [False, True])
def test_matching_non_pytest_pr_failure_is_not_retried_as_a_flake(
    area_lint: bool,
) -> None:
    api = ReplayGitHub()
    lint_failure(api)
    api.main = dict(api.run, id=200, head_branch="main", event="push")
    api.main_jobs = copy.deepcopy(api.jobs[1])
    if area_lint:
        api.run.update(
            name="PR area checks / synchronize / ready",
            path=".github/workflows/pr_ci.yml",
        )
        api.jobs[1][0]["name"] = "ubuntu-lint / lint"
        api.main_by_workflow["ubuntu_ci.yml"] = api.main
    assert Observer(api).process(api.run, rerun_tests=True) == 2
    assert api.retried == []


@pytest.mark.parametrize("infrastructure", [True, False])
def test_same_head_label_only_router_run_does_not_supersede_real_validation(
    infrastructure: bool,
) -> None:
    api = ReplayGitHub()
    api.run.update(
        name="PR area checks / synchronize / ready",
        path=".github/workflows/pr_ci.yml",
    )
    api.jobs[1][0]["name"] = "macos / test-macos"
    api.other_runs = [dict(api.run, id=999, conclusion="success")]
    api.run_jobs[999] = [
        {
            "id": 9999,
            "name": "Documentation freshness (label event)",
            "conclusion": "skipped",
            "steps": [],
        }
    ]
    if infrastructure:
        api.annotation_text = "The hosted runner lost communication with the server"
        api.evidence_text = ""
        Observer(api).process(api.run)
        assert len(api.retried) == 1
    else:
        api.main = dict(
            api.run, id=200, name="CI macOS", head_branch="main", event="push"
        )
        api.main_by_workflow["macos_ci.yml"] = api.main
        api.main_jobs = [recorded("test_failure")]
        assert Observer(api).process(api.run, rerun_tests=True) == 2
        assert "ci-red-main" in api.labels


def test_label_run_for_a_new_head_still_supersedes_old_validation() -> None:
    api = ReplayGitHub()
    api.run.update(
        name="PR area checks / synchronize / ready",
        path=".github/workflows/pr_ci.yml",
    )
    api.other_runs = [dict(api.run, id=999, head_sha="b" * 40)]
    api.annotation_text = "The hosted runner lost communication with the server"
    Observer(api).process(api.run)
    assert api.retried == []


def test_old_cancelled_sibling_is_retried_by_run_not_rejected_old_job_id() -> None:
    api = ReplayGitHub()
    first = recorded("lost_runner")
    second = dict(first, id=first["id"] + 1, name="other cancelled job")
    api.jobs[1] = [first, second]
    api.jobs[2] = [dict(first, conclusion="success")]
    api.run.update(run_attempt=2, conclusion="cancelled")
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun"]
    assert second["id"] in api.retried
    assert second["name"] in ledger_comments(api)[0]


def test_failed_infrastructure_siblings_are_retried_together_and_each_audited() -> None:
    api = ReplayGitHub()
    first = api.jobs[1][0]
    second = dict(first, id=first["id"] + 1, name="other network job")
    api.jobs[1].append(second)
    api.annotation_text = "Upstream package mirror unreachable"
    api.evidence_text = ""
    Observer(api).process(api.run)
    assert api.rerun_scopes == ["rerun-failed-jobs"]
    assert api.retried == [first["id"], second["id"]]
    assert len(ledger_comments(api)) == 1
    assert "Retry accepted:" in ledger_comments(api)[0]
    assert second["name"] in ledger_comments(api)[0]


def test_concurrent_committed_quarantine_is_reconciled_after_stale_label_delete() -> (
    None
):
    api = ReplayGitHub()
    api.run["conclusion"] = "success"
    api.labels.add("ci-red-main")

    def competing_failure() -> None:
        state = {"workflow": 987, "sha": api.run["head_sha"], "active": True}
        api.api(
            "POST",
            "issues/123/comments",
            {"body": f"(AI): <!-- ci-quarantine {json.dumps(state)} -->"},
        )

    api.on_label_delete = competing_failure
    Observer(api).process(api.run)
    assert "ci-red-main" in api.labels


@pytest.mark.parametrize("closed", [True, False])
def test_late_old_head_observer_cannot_restore_label_after_cleanup(
    closed: bool,
) -> None:
    api = ReplayGitHub()
    api.main = dict(api.run, id=200, head_branch="main", event="push")
    api.main_jobs = [recorded("test_failure")]
    api.labels.add("ci-red-main")
    if closed:
        api.pr_state = "closed"
    else:
        api.pr_sha = "b" * 40
    Quarantine(api).reset(123)
    assert "ci-red-main" not in api.labels
    Observer(api).process(api.run)
    assert "ci-red-main" not in api.labels
    assert api.comments.get(123, []) == []


def test_deliberately_cancelled_started_job_prevents_restarting_queued_sibling() -> (
    None
):
    api = ReplayGitHub()
    api.run["conclusion"] = "cancelled"
    api.jobs[1][0]["conclusion"] = "cancelled"
    api.jobs[1].append(dict(recorded("lost_runner"), name="queued sibling"))
    Observer(api).process(api.run, rerun_tests=True)
    assert api.retried == []
    assert api.issues == []


def test_closed_newer_duplicate_is_not_reopened_instead_of_canonical_bug() -> None:
    api = ReplayGitHub()
    marker = f"<!-- ci-flaky:{'a' * 64} -->"
    original = api.api(
        "POST",
        "issues",
        {
            "title": "Flaky: same test",
            "body": f"(AI): {marker}\n\nEvidence",
            "labels": ["ci-automation"],
        },
    )
    duplicate = api.api(
        "POST",
        "issues",
        {
            "title": "Flaky: same test",
            "body": f"(AI): {marker}\n\nEvidence",
            "labels": ["ci-automation"],
        },
    )
    api.api("PATCH", f"issues/{duplicate['number']}", {"state": "closed"})
    issue = Observer(api).issue("Flaky: same test", marker, "new evidence")
    assert issue["number"] == original["number"]
    assert [item["number"] for item in api.issues if item["state"] == "open"] == [
        original["number"]
    ]


def test_replayed_recovery_does_not_reopen_resolved_bug_but_new_evidence_does() -> None:
    api = ReplayGitHub()
    api.run.update(run_attempt=2, conclusion="success")
    api.jobs[2] = [passed_job()]
    Observer(api).process(api.run)
    bug = api.issues[0]
    api.api("PATCH", f"issues/{bug['number']}", {"state": "closed"})
    Observer(api).process(api.run)
    assert bug["state"] == "closed"
    api.run["id"] = 101
    Observer(api).process(api.run)
    assert bug["state"] == "open"
    assert len(api.issues) == 1


def test_busy_week_is_partitioned_past_api_cap_and_boundary_runs_are_deduplicated() -> (
    None
):
    api = ReplayGitHub()
    now = datetime(2026, 11, 14, tzinfo=timezone.utc)
    start = now - timedelta(days=1)
    api.runs = [
        dict(
            api.run,
            id=1000 + index,
            run_attempt=2 if index % 2 else 1,
            created_at=(start + timedelta(minutes=index)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        )
        for index in range(1001)
    ]
    Observer(api).rollup(now=now)
    assert "| 1001 | 500 |" in ledger_comments(api)[0]


def test_attempt_ten_does_not_dispatch_an_eleventh_attempt() -> None:
    api = ReplayGitHub()
    api.run.update(run_attempt=10, conclusion="cancelled")
    api.jobs[1] = [recorded("lost_runner")]
    Observer(api).process(api.run)
    assert api.retried == []
    assert api.issues == []


def test_push_during_audit_cannot_restart_a_superseded_head() -> None:
    api = ReplayGitHub()
    api.annotation_text = "The hosted runner lost communication with the server"

    def newer_push() -> None:
        api.other_runs = [dict(api.run, id=999, head_sha="b" * 40, status="queued")]

    api.on_audit = newer_push
    Observer(api).process(api.run)
    assert api.retried == []
    assert any("not dispatched" in comment for comment in ledger_comments(api))


@pytest.mark.parametrize("closed", [True, False])
def test_pr_change_during_audit_blocks_retry_before_new_run_exists(
    closed: bool,
) -> None:
    api = ReplayGitHub()
    api.annotation_text = "The hosted runner lost communication with the server"

    def changed_pr() -> None:
        if closed:
            api.pr_state = "closed"
        else:
            api.pr_sha = "b" * 40

    api.on_audit = changed_pr
    Observer(api).process(api.run)
    assert api.retried == []
    assert any("not dispatched" in comment for comment in ledger_comments(api))


def test_2776_indented_nested_subprocess_pytest_errors_are_not_reported_as_flaky() -> (
    None
):
    real_log = "\n".join(
        [
            "2026-12-17T00:22:25.0466560Z E         =========================== short test summary info ============================",
            "2026-12-17T00:22:25.0468230Z E         ERROR out/pytest-tmp/popen-gw1/test_2762_shared_monotonic_dea0/test_shared_budget.py::test_sum_exceeds_single_deadline - tests.timeout_guard.TestTimeoutError: Test setup timed out after 1.5s total budget (1.50s remaining in setup) (out/pytest-tmp/popen-gw1/test_2762_shared_monotonic_dea0/test_shared_budget.py::test_sum_exceeds_single_deadline)",
            "2026-12-17T00:22:25.0469700Z E         1 passed, 1 error in 1.80s",
            "2026-12-17T00:22:25.0708360Z =========================== short test summary info ============================",
            "2026-12-17T00:22:25.3235900Z FAILED tests/test_ci_test_timeouts.py::test_2762_shared_monotonic_deadline_spans_setup_and_call - AssertionError: .E                                                                       [100%]",
            "2026-12-17T00:22:25.3247750Z   =========================== short test summary info ============================",
            "2026-12-17T00:22:25.3250110Z   ERROR out/pytest-tmp/popen-gw1/test_2762_shared_monotonic_dea0/test_shared_budget.py::test_sum_exceeds_single_deadline - tests.timeout_guard.TestTimeoutError: Test setup timed out after 1.5s total budget (1.50s remaining in setup) (out/pytest-tmp/popen-gw1/test_2762_shared_monotonic_dea0/test_shared_budget.py::test_sum_exceeds_single_deadline)",
            "2026-12-17T00:22:25.3251530Z   1 passed, 1 error in 1.80s",
        ]
    )
    expected_test = (
        "tests/test_ci_test_timeouts.py::"
        "test_2762_shared_monotonic_deadline_spans_setup_and_call"
    )
    failure = classify(recorded("test_failure"), Evidence("", real_log))
    assert failure.tests == [expected_test]

    api = ReplayGitHub()
    api.evidence_text = real_log
    api.run.update(run_attempt=2, conclusion="success")
    api.jobs[2] = [passed_job()]
    Observer(api).process(api.run)
    titles = [issue["title"] for issue in api.issues]
    assert titles == [f"Flaky: {expected_test}"]


def test_2776_classify_ignores_indented_and_non_repository_test_paths() -> None:
    log = "\n".join(
        [
            "2026-12-17T00:22:25.3235900Z   FAILED tests/test_indented.py::test_one - AssertionError",
            "2026-12-17T00:22:25.3235900Z   ERROR tests/test_indented.py::test_two - RuntimeError",
            "E   FAILED tests/test_indented.py::test_three - AssertionError",
            "  FAILED tests/test_indented.py::test_four - AssertionError",
            "2026-12-17T00:22:25.3235900Z ERROR out/pytest-tmp/popen-gw1/test_shared.py::test_temp - AssertionError",
            r"2026-12-17T00:22:25.3235900Z ERROR out\pytest-tmp\popen-gw1\test_shared.py::test_win_temp - AssertionError",
            "FAILED tmp/test_scratch.py::test_tmp - AssertionError",
            "FAILED ./tmp/test_scratch.py::test_dot_tmp - AssertionError",
            "FAILED /tmp/pytest-of-runner/test_abs.py::test_abs - AssertionError",
            r"ERROR C:\Temp\pytest-tmp\test_win.py::test_drive_c - RuntimeError",
            r"ERROR D:\temp\test_win.py::test_drive_d - RuntimeError",
            "FAILED ../outside/test_escape.py::test_parent - AssertionError",
            "2026-12-17T00:22:25.3235900Z FAILED tests/test_alpha.py::test_ok - AssertionError",
            "2026-12-17T00:22:25.3235900Z \x1b[31mERROR\x1b[0m tests/test_beta.py::test_ansi - RuntimeError",
            r"FAILED tests\test_win.py::test_path[one path] - AssertionError",
            "ERROR packaging/windows-arm64/tests/test_pkg.py::test_nested\r",
        ]
    )
    failure = classify(recorded("test_failure"), Evidence("", log))
    assert failure.tests == sorted(
        [
            "tests/test_alpha.py::test_ok",
            "tests/test_beta.py::test_ansi",
            r"tests\test_win.py::test_path[one path]",
            "packaging/windows-arm64/tests/test_pkg.py::test_nested",
        ]
    )
