"""A failed or mismatched dispatch must never authorize a public release."""

from __future__ import annotations

import re
import time
from typing import Any

import pytest

from scripts import ci_release_gate as gate
from tests.test_github_actions_policy import (
    WORKFLOWS,
    event_path_filters,
    matches_workflow_condition,
)

CI_POLICY = True

REPO = "WGSExtract/wgsextract-cli"
TAG = "v1.2.3"
SHA = "a" * 40


@pytest.fixture(autouse=True)
def missing_local_certification(monkeypatch: pytest.MonkeyPatch) -> None:
    def request(endpoint: str) -> dict[str, str] | list[Any]:
        if endpoint == f"repos/{REPO}/commits/{SHA}/status?per_page=100":
            return {"sha": SHA}
        assert endpoint == f"repos/{REPO}/commits/{SHA}/statuses?per_page=100&page=1"
        return []

    monkeypatch.setattr(gate, "gh_api", request)


@pytest.mark.parametrize("name", [*gate.BUILD_GATES, gate.GUI, gate.LAB])
def test_release_gates_never_start_on_pr_queue_push_or_schedule(name: str) -> None:
    workflow = WORKFLOWS / name
    assert event_path_filters(workflow, "workflow_dispatch") is not None
    for event in ("pull_request", "merge_group", "push", "schedule", "workflow_call"):
        assert event_path_filters(workflow, event) is None
    assert f"uses: ./.github/workflows/{name}" not in (
        WORKFLOWS / "pr_ci.yml"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", gate.FULL_OS_GATES)
def test_release_os_lanes_can_dispatch_but_do_not_run_on_main_push(name: str) -> None:
    workflow = WORKFLOWS / name
    assert event_path_filters(workflow, "workflow_dispatch") is not None
    assert event_path_filters(workflow, "schedule") is not None
    assert event_path_filters(workflow, "push") is None


@pytest.mark.parametrize(
    ("preflight_result", "cancelled", "allowed"),
    [
        ("success", False, True),
        ("failure", False, False),
        ("skipped", False, False),
        ("success", True, False),
    ],
)
def test_existing_tag_can_publish_only_after_green_preflight(
    preflight_result: str, cancelled: bool, allowed: bool
) -> None:
    source = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    preflight, publish = source.split("\n  preflight:\n", 1)[1].split(
        "\n  publish:\n", 1
    )
    assert "actions: write" in preflight and "contents: write" not in preflight
    assert "needs: [resolve, preflight]" in publish
    condition = re.search(r"^    if: \$\{\{ (.+) \}\}", publish, re.M)
    assert condition is not None
    assert (
        matches_workflow_condition(
            condition[1],
            {
                "cancelled()": cancelled,
                "needs.resolve.result": "success",
                "needs.preflight.result": preflight_result,
            },
        )
        is allowed
    )
    assert "gh release create" not in source.split("\n  publish:\n", 1)[0]
    assert "artifact-ids: ${{ needs.preflight.outputs.gui_artifact }}" in publish
    before_publication = publish.split("gh release edit", 1)[0]
    before_notes_handoff = before_publication.split("::notice::Preflight passed.", 1)[0]
    assert '--verify-smoke "$SMOKE_RUN" "$SMOKE_ATTEMPT"' in before_notes_handoff
    assert '--local-macos-builds "$LOCAL_MACOS_BUILDS"' in before_notes_handoff
    assert event_path_filters(WORKFLOWS / "release.yml", "push") == {
        "branches": ["main"],
        "paths": ["pyproject.toml"],
    }


# Fake tree paths under the gates' own input folders; no native file is read.
ALIGNERS, DEEPVARIANT, CLAIR3 = (
    gate.MACOS_BUILD_INPUTS[name].paths for name in gate.MACOS_BUILD_GATES
)
NATIVE_DOCS = f"{ALIGNERS[0]}FIXTURE.md"
ALIGNER_SOURCE = f"{ALIGNERS[0]}bwa/fixture.c"
SHARED_NATIVE_TEST = f"{DEEPVARIANT[1]}fixture.sh"
CLAIR3_SOURCE = f"{CLAIR3[1]}fixture.py"
BUILD_TREE = dict.fromkeys(
    (
        "LICENSE",
        f"{ALIGNERS[0]}fixture.cmake",
        NATIVE_DOCS,
        ALIGNER_SOURCE,
        SHARED_NATIVE_TEST,
        f"{DEEPVARIANT[0]}fixture.cpp",
        CLAIR3_SOURCE,
        f"{CLAIR3[0]}recipe.yaml",
        ".github/actions/compiler-cache/action.yml",
        ".github/actions/setup-pixi/action.yml",
        "scripts/macos-build/common.sh",
        *(
            f"scripts/macos-build/{gate}.sh"
            for gate in ("aligners", "deepvariant", "clair3")
        ),
        *(f".github/workflows/{name}" for name in gate.MACOS_BUILD_GATES),
    ),
    "1" * 40,
)


def release_artifact_id(run_id: int) -> int:
    """Each fake GUI run has its own artifact, so tests see which one publishes."""
    return 10_000 + run_id


def tree(files: dict[str, str], truncated: bool = False) -> dict[str, Any]:
    entries = [
        {"path": path, "mode": "100644", "type": "blob", "sha": blob}
        for path, blob in files.items()
    ]
    return {
        "truncated": truncated,
        "tree": [{"path": ALIGNERS[0].rstrip("/"), "type": "tree"}, *entries],
    }


class PreflightAPI:
    def __init__(self, bad_workflow: str, bad_run: dict[str, Any]) -> None:
        self.bad_workflow = bad_workflow
        self.bad_run = bad_run
        self.runs: dict[int, dict[str, Any]] = {}
        self.prior: list[dict[str, Any]] = []
        self.trees: dict[str, dict[str, Any]] = {}
        self.expired: set[int] = set()
        self.dispatched: list[str] = []
        self.app_input: str | None = None
        self.gui_completed = False
        self.lab_checked = False

    def add_prior(self, run_id: int, workflow: str, **changes: Any) -> None:
        run = {
            "id": run_id,
            "path": f".github/workflows/{workflow}",
            "head_repository": {"full_name": REPO},
            "head_branch": TAG,
            "head_sha": SHA,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "display_title": gate.FULL_SUITE_TITLES.get(workflow, workflow),
            "created_at": "2026-01-01T00:00:00Z",
            "run_started_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T01:00:00Z",
            **changes,
        }
        self.prior.append(run)
        self.runs[run_id] = run

    def request(
        self, endpoint: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if payload is None:
            if "/actions/runs?" in endpoint:
                return {
                    "workflow_runs": [
                        run for run in self.prior if run["head_sha"] == SHA
                    ]
                }
            if "/actions/workflows/" in endpoint:
                path = ".github/workflows/" + endpoint.split("/")[-2]
                return {
                    "workflow_runs": [run for run in self.prior if run["path"] == path]
                }
            if "/git/trees/" in endpoint:
                commit = endpoint.split("/")[-1].split("?")[0]
                return self.trees.get(commit, tree(BUILD_TREE))
            if "/attempts/" in endpoint:
                return {"jobs": [], "total_count": 0}
            if endpoint.endswith("/artifacts?name=gui-release-assets"):
                run_id = int(endpoint.split("/")[-2])
                return {
                    "artifacts": [
                        {
                            "id": release_artifact_id(run_id),
                            "name": "gui-release-assets",
                            "expired": run_id in self.expired,
                        }
                    ]
                }
            run = self.runs[int(endpoint.rsplit("/", 1)[1])]
            if run["path"].endswith(f"/{gate.GUI}"):
                self.gui_completed = True
            if run["path"].endswith(f"/{gate.LAB}"):
                self.lab_checked = True
            return run
        assert payload["ref"] == TAG
        workflow = endpoint.split("/")[-2]
        self.dispatched.append(workflow)
        inputs = payload["inputs"]
        run_id = len(self.runs) + 1
        if workflow == gate.GUI:
            assert inputs == {"tag": TAG, "candidate": True}
            self.app_input = str(run_id)
        elif workflow == gate.LAB:
            assert self.gui_completed
            assert inputs == {"app_run": self.app_input, "candidate": True}
        elif workflow == gate.CLI_SMOKE:
            assert inputs in ({}, {"skip-macos": True})
        else:
            assert not inputs  # native builds must not publish tool releases
        run = {
            "id": run_id,
            "path": f".github/workflows/{workflow}",
            "head_repository": {"full_name": REPO},
            "head_branch": TAG,
            "head_sha": SHA,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        if workflow == gate.CLI_SMOKE:
            run["display_title"] = (
                "CLI package and benchmark smoke (Linux and Windows)"
                if inputs.get("skip-macos")
                else "CLI package and benchmark smoke"
            )
        if workflow == self.bad_workflow:
            run.update(self.bad_run)
        self.runs[run_id] = run
        return {"workflow_run_id": run_id}


def test_candidate_requires_gui_artifacts_and_full_install_lab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    assert (str(result.gui_run), result.gui_artifact) == (
        api.app_input,
        release_artifact_id(result.gui_run),
    )
    assert api.lab_checked
    assert len(api.runs) == len(gate.FULL_OS_GATES) + len(gate.BUILD_GATES) + 2


@pytest.mark.parametrize(
    ("status_update", "permission", "local_macos"),
    [
        ({}, "write", True),
        (
            {"url": f"https://api.github.com/repos/{REPO}/statuses/{'b' * 40}"},
            "write",
            False,
        ),
        ({"state": "failure"}, "write", False),
        ({"context": "Local-CI/Macos-Arm64", "state": "pending"}, "write", False),
        ({"context": "local-ci/macos-x64"}, "write", False),
        ({}, "read", False),
        ({"description": f"macbook 420 pytest 65s sha256:{'c' * 64}"}, "write", False),
    ],
)
def test_1874_only_trusted_exact_tag_certification_replaces_macos_test_legs(
    monkeypatch: pytest.MonkeyPatch,
    status_update: dict[str, str],
    permission: str,
    local_macos: bool,
) -> None:
    api = PreflightAPI("", {})
    status: dict[str, Any] = {
        "context": "local-ci/macos-arm64",
        "state": "success",
        "url": f"https://api.github.com/repos/{REPO}/statuses/{SHA}",
        "creator": {"login": "certifier"},
        "description": f"release {TAG}: macbook 420 pytest 65s sha256:{'c' * 64}",
        **status_update,
    }

    def local_status_api(endpoint: str) -> dict[str, str] | list[dict[str, Any]]:
        if endpoint == f"repos/{REPO}/commits/{SHA}/status?per_page=100":
            return {"sha": SHA}
        if endpoint == f"repos/{REPO}/commits/{SHA}/statuses?per_page=100&page=1":
            if status["state"] == "pending":
                return [
                    status,
                    {**status, "context": "local-ci/macos-arm64", "state": "success"},
                ]
            return [status]
        assert endpoint == f"repos/{REPO}/collaborators/certifier/permission"
        return {"permission": permission}

    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(gate, "gh_api", local_status_api)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    smoke = api.runs[result.smoke_run]
    assert result.local_macos == local_macos
    assert ("(Linux and Windows)" in smoke["display_title"]) == local_macos
    dispatched = {run["path"].split("/")[-1] for run in api.runs.values()}
    assert ("macos_ci.yml" in dispatched) != local_macos
    assert {
        "gui-distribution.yml",
        "install_lab.yml",
        "macos_aligners.yml",
        "macos_deepvariant.yml",
        "macos_clair3.yml",
    } <= dispatched
    if local_macos:
        status["state"] = "error"
        with pytest.raises(ValueError, match="certification .* no longer valid"):
            gate.verify_smoke(
                REPO, TAG, SHA, result.smoke_run, result.smoke_attempt, local_macos=True
            )


def test_release_smoke_gets_macos_pool_before_other_candidate_workflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    needs_macos = {
        "cli_smoke.yml",
        "gui-distribution.yml",
        "install_lab.yml",
        "macos_ci.yml",
        "macos_aligners.yml",
        "macos_deepvariant.yml",
        "macos_clair3.yml",
    }
    active_macos: int | None = None
    requested_macos: list[str] = []
    waited: set[int] = set()
    windows_finished = False

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal active_macos, windows_finished
        response = api.request(endpoint, payload)
        if payload is not None:
            workflow = endpoint.split("/")[-2]
            if workflow in needs_macos:
                assert active_macos is None
                active_macos = response["workflow_run_id"]
                requested_macos.append(workflow)
        elif response.get("id") == active_macos and active_macos is not None:
            if active_macos not in waited:
                waited.add(active_macos)
                return {**response, "status": "queued", "conclusion": None}
            assert windows_finished
            active_macos = None
        elif response.get("path", "").endswith("/windows_ci.yml"):
            windows_finished = True
        return response

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)

    assert requested_macos[:3] == [
        "cli_smoke.yml",
        "gui-distribution.yml",
        "install_lab.yml",
    ]
    assert set(requested_macos) == needs_macos
    assert active_macos is None


@pytest.mark.parametrize(
    ("workflow", "bad_run", "error"),
    [
        (gate.GUI, {"head_sha": "b" * 40}, "not a dispatch"),
        (gate.GUI, {"path": ".github/workflows/unrelated.yml"}, "not a dispatch"),
        (gate.GUI, {"conclusion": "cancelled"}, "concluded cancelled"),
        (gate.LAB, {"conclusion": "failure"}, "concluded failure"),
        ("windows_ci.yml", {"conclusion": "failure"}, "concluded failure"),
    ],
)
def test_failed_or_foreign_run_refuses_to_complete_preflight(
    monkeypatch: pytest.MonkeyPatch, workflow: str, bad_run: dict[str, Any], error: str
) -> None:
    api = PreflightAPI(workflow, bad_run)
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match=error):
        gate.preflight(REPO, TAG, SHA)
    assert api.lab_checked is (workflow == gate.LAB)
    if workflow == "windows_ci.yml":
        assert api.app_input is None


def test_retry_waits_for_previous_tagged_macos_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    old_macos_running = True

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if "/actions/runs?" in endpoint:
            assert f"branch={TAG}&head_sha={SHA}" in endpoint
            return {
                "workflow_runs": [
                    {
                        "path": ".github/workflows/macos_ci.yml",
                        "status": "in_progress" if old_macos_running else "completed",
                    },
                    {"path": ".github/workflows/linux_arm64.yml", "status": "queued"},
                ]
            }
        if payload is not None:
            assert not old_macos_running
        return api.request(endpoint, payload)

    def release_runner(_: int) -> None:
        nonlocal old_macos_running
        old_macos_running = False

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", release_runner)
    gate.preflight(REPO, TAG, SHA)


@pytest.mark.parametrize(
    ("assignment_lost", "retry_succeeds", "retry_attempt"),
    [(True, True, 2), (True, False, 2), (False, False, 2), (True, True, 3)],
)
def test_install_lab_retries_only_verified_runner_loss_once(
    monkeypatch: pytest.MonkeyPatch,
    assignment_lost: bool,
    retry_succeeds: bool,
    retry_attempt: int,
) -> None:
    api = PreflightAPI(gate.LAB, {"conclusion": "failure"})
    retries = 0
    old_attempt_seen = False

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal old_attempt_seen
        if "/attempts/1/jobs?" in endpoint:
            return {
                "total_count": 1,
                "jobs": [
                    {
                        "id": 100,
                        "labels": ["macos-26"],
                        "runner_name": "",
                        "steps": [],
                        "conclusion": "cancelled",
                    },
                ],
            }
        response = api.request(endpoint, payload)
        if retries and response.get("path", "").endswith(f"/{gate.LAB}"):
            if not old_attempt_seen:
                old_attempt_seen = True
                return response
            return {
                **response,
                "run_attempt": retry_attempt,
                "conclusion": "success" if retry_succeeds else "failure",
            }
        return response

    def github(endpoint: str, payload: dict[str, Any] | None = None) -> str:
        nonlocal retries
        if endpoint.endswith("/actions/jobs/100/rerun"):
            retries += 1
            return ""
        assert endpoint.endswith("/check-runs/100/annotations")
        if not assignment_lost:
            return "[]"
        return (
            '[{"annotation_level":"failure","message":'
            '"The job was not acquired by Runner of type hosted even after multiple attempts"}]'
        )

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(gate, "github", github)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    if retry_attempt > 2:
        with pytest.raises(
            ValueError, match="install_lab.yml run .* changed during retry"
        ):
            gate.preflight(REPO, TAG, SHA)
    elif retry_succeeds:
        result = gate.preflight(REPO, TAG, SHA)
        assert (str(result.gui_run), result.gui_artifact) == (
            api.app_input,
            release_artifact_id(result.gui_run),
        )
    else:
        with pytest.raises(
            ValueError, match="install_lab.yml run .* concluded failure"
        ):
            gate.preflight(REPO, TAG, SHA)
    assert retries == int(assignment_lost)


@pytest.mark.parametrize(
    ("prior_change", "late_attempt", "error"),
    [
        ({}, 3, ""),
        ({"head_branch": "main"}, 3, "not a dispatch"),
        ({"head_sha": "b" * 40}, 3, "not a dispatch"),
        ({}, 4, "changed since validation"),
    ],
)
def test_retry_reuses_only_stable_successful_smoke_for_the_release_tag(
    monkeypatch: pytest.MonkeyPatch,
    prior_change: dict[str, Any],
    late_attempt: int,
    error: str,
) -> None:
    api = PreflightAPI("", {})
    prior_run = {
        "id": 100,
        "path": ".github/workflows/cli_smoke.yml",
        "head_repository": {"full_name": REPO},
        "head_branch": TAG,
        "head_sha": SHA,
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 3,
        "display_title": "CLI package and benchmark smoke",
    }

    publish_started = False

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if "/actions/runs?" in endpoint:
            return {"workflow_runs": [prior_run]}
        if endpoint.endswith("/actions/runs/100"):
            return {
                **prior_run,
                **prior_change,
                "run_attempt": (
                    4 if publish_started else late_attempt if api.lab_checked else 3
                ),
            }
        return api.request(endpoint, payload)

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    if error:
        with pytest.raises(ValueError, match=error):
            gate.preflight(REPO, TAG, SHA)
    else:
        result = gate.preflight(REPO, TAG, SHA)
        assert (str(result.gui_run), result.gui_artifact) == (
            api.app_input,
            release_artifact_id(result.gui_run),
        )
        assert api.lab_checked
        publish_started = True
        with pytest.raises(ValueError, match="changed since validation"):
            gate.verify_smoke(REPO, TAG, SHA, result.smoke_run, result.smoke_attempt)
    assert not any(run["path"] == prior_run["path"] for run in api.runs.values())


def test_1874_reduced_smoke_from_prior_release_needs_current_certification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if "/actions/runs?" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "path": ".github/workflows/cli_smoke.yml",
                        "status": "completed",
                        "conclusion": "success",
                        "display_title": "CLI package and benchmark smoke (Linux and Windows)",
                        "id": 100,
                    }
                ]
            }
        return api.request(endpoint, payload)

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    assert result.smoke_run != 100
    assert not result.local_macos
    assert (
        api.runs[result.smoke_run]["display_title"] == "CLI package and benchmark smoke"
    )
    assert any(
        run["path"] == ".github/workflows/macos_ci.yml" for run in api.runs.values()
    )


def test_gui_rerun_during_install_lab_cannot_change_the_validated_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        response = api.request(endpoint, payload)
        if api.lab_checked and response.get("path", "").endswith(f"/{gate.GUI}"):
            return {**response, "run_attempt": 2}
        return response

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match="changed during preflight"):
        gate.preflight(REPO, TAG, SHA)


def test_publish_starts_the_app_release_watch() -> None:
    source = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    watch = source.split("\n  release-watch:\n", 1)[1]
    assert "needs: publish" in watch
    assert "needs.publish.result == 'success'" in watch
    assert "actions: write" in watch
    assert "gh workflow run app_release_watch.yml" in watch
    assert "gh workflow run pages.yml" in watch


def test_verify_skips_duplicate_full_pytest_before_preflight() -> None:
    source = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    verify = source.split("\n  verify:\n", 1)[1].split("\n  tag:\n", 1)[0]
    assert "pixi run lint" in verify
    assert "pixi run typecheck" in verify
    assert "pixi run package-smoke" in verify
    assert "pixi run test " not in verify


def test_unassigned_macos_job_retries_up_to_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI(gate.LAB, {"conclusion": "failure"})
    retries = 0

    def request(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(1, gate.MAX_UNASSIGNED_MACOS_RETRIES + 2):
            if f"/attempts/{attempt}/jobs?" in endpoint:
                return {
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 200 + attempt,
                            "labels": ["macos-26"],
                            "runner_name": "",
                            "steps": [],
                            "conclusion": "cancelled",
                        },
                    ],
                }
        response = api.request(endpoint, payload)
        if response.get("path", "").endswith(f"/{gate.LAB}"):
            return {
                **response,
                "run_attempt": retries + 1,
                "conclusion": "success"
                if retries == gate.MAX_UNASSIGNED_MACOS_RETRIES
                else "failure",
            }
        return response

    def github(endpoint: str, payload: dict[str, Any] | None = None) -> str:
        nonlocal retries
        if "/actions/jobs/" in endpoint and endpoint.endswith("/rerun"):
            retries += 1
            return ""
        assert "/check-runs/" in endpoint and endpoint.endswith("/annotations")
        return (
            '[{"annotation_level":"failure","message":'
            '"The job was not acquired by Runner of type hosted even after multiple attempts"}]'
        )

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(gate, "github", github)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    assert retries == gate.MAX_UNASSIGNED_MACOS_RETRIES
    assert result.gui_run is not None
