"""Dispatch and verify the first-party release preflight for one tagged commit."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import (  # noqa: E402
    RELEASE_TAG_PATTERN,
    gh_api,
    macos_release_certified,
)

MACOS_OS_GATE = "macos_ci.yml"
MACOS_BUILD_GATES = ("macos_aligners.yml", "macos_deepvariant.yml", "macos_clair3.yml")
CLI_SMOKE = "cli_smoke.yml"
FULL_SMOKE_TITLE = "CLI package and benchmark smoke"
NON_MACOS_SMOKE_TITLE = "CLI package and benchmark smoke (Linux and Windows)"
FULL_OS_GATES = (
    "ubuntu_ci.yml",
    "windows_ci.yml",
    MACOS_OS_GATE,
    "linux_arm64.yml",
)
BUILD_GATES = (
    "linux_aligners.yml",
    "linux_deepvariant.yml",
    *MACOS_BUILD_GATES,
    "gui-tauri-installer.yml",
    "pharmcat_e2e.yml",
    "gkl_windows.yml",
    "gatk_windows.yml",
    CLI_SMOKE,
)
GUI = "gui-distribution.yml"
LAB = "install_lab.yml"
MACOS_WORKFLOWS = (CLI_SMOKE, GUI, LAB, MACOS_OS_GATE, *MACOS_BUILD_GATES)


class PreflightResult(NamedTuple):
    gui_run: int
    gui_artifact: int
    smoke_run: int
    smoke_attempt: int
    local_macos: bool


def github(endpoint: str, payload: dict[str, Any] | None = None) -> str:
    args = ["gh", "api", "-H", "X-GitHub-Api-Version: 2026-03-10", endpoint]
    if payload is not None:
        args += ["--method", "POST", "--input", "-"]
    response = subprocess.run(
        args,
        input=None if payload is None else json.dumps(payload),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    return response.stdout


def api(endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(github(endpoint, payload))
    return result


def dispatch(repository: str, ref: str, workflow: str, **inputs: str | bool) -> int:
    run = api(
        f"repos/{repository}/actions/workflows/{workflow}/dispatches",
        {"ref": ref, "inputs": inputs},
    )
    run_id = run["workflow_run_id"]
    if type(run_id) is not int or run_id < 1:
        raise ValueError(f"{workflow} did not return a run ID")
    print(
        f"{workflow}: https://github.com/{repository}/actions/runs/{run_id}", flush=True
    )
    return run_id


def validated_run(
    repository: str, tag: str, sha: str, workflow: str, run_id: int
) -> dict[str, Any]:
    run = api(f"repos/{repository}/actions/runs/{run_id}")
    if (
        run.get("id") != run_id
        or (run.get("head_repository") or {}).get("full_name") != repository
        or run.get("path") != f".github/workflows/{workflow}"
        or run.get("event") != "workflow_dispatch"
        or run.get("head_branch") != tag
        or run.get("head_sha") != sha
    ):
        raise ValueError(f"{workflow} run {run_id} is not a dispatch of {sha}")
    return run


def run_attempt(run: dict[str, Any], workflow: str, run_id: int) -> int:
    attempt = run["run_attempt"]
    if type(attempt) is not int or attempt < 1:
        raise ValueError(f"{workflow} run {run_id} has no valid attempt")
    return attempt


def completed_attempt(run: dict[str, Any], workflow: str, run_id: int) -> int | None:
    if run["status"] != "completed":
        return None
    if run.get("conclusion") != "success":
        raise ValueError(f"{workflow} run {run_id} concluded {run.get('conclusion')}")
    return run_attempt(run, workflow, run_id)


def successful_attempt(
    repository: str, tag: str, sha: str, workflow: str, run_id: int
) -> int | None:
    return completed_attempt(
        validated_run(repository, tag, sha, workflow, run_id), workflow, run_id
    )


def unassigned_macos_job(repository: str, run_id: int, attempt: int) -> int | None:
    result = api(
        f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
    )
    jobs = result["jobs"]
    if len(jobs) != result["total_count"]:
        return None
    cancelled = [job for job in jobs if job["conclusion"] not in ("success", "skipped")]
    if len(cancelled) != 1:
        return None
    job = cancelled[0]
    if (
        job["conclusion"] != "cancelled"
        or job["runner_name"] != ""
        or job["steps"] != []
        or not any(label.startswith("macos-") for label in job["labels"])
    ):
        return None
    job_id = job["id"]
    if type(job_id) is not int or job_id < 1:
        return None
    annotations = json.loads(
        github(f"repos/{repository}/check-runs/{job_id}/annotations")
    )
    if not any(
        annotation["annotation_level"] == "failure"
        and annotation["message"]
        == "The job was not acquired by Runner of type hosted even after multiple attempts"
        for annotation in annotations
    ):
        return None
    return job_id


def release_artifact(repository: str, gui_id: int) -> int:
    result = api(
        f"repos/{repository}/actions/runs/{gui_id}/artifacts?name=gui-release-assets"
    )
    artifacts = result["artifacts"]
    if (
        len(artifacts) != 1
        or artifacts[0]["name"] != "gui-release-assets"
        or artifacts[0]["expired"]
        or type(artifacts[0]["id"]) is not int
        or artifacts[0]["id"] < 1
    ):
        raise ValueError(f"GUI distribution {gui_id} has no unique release artifact")
    artifact_id: int = artifacts[0]["id"]
    return artifact_id


def macos_dispatches(
    repository: str, tag: str, *, reuse_smoke: bool, local_macos: bool
) -> Iterator[tuple[str, int]]:
    # Advance only after the previous run succeeds, so it has released its runners.
    if not reuse_smoke:
        inputs = {"skip-macos": True} if local_macos else {}
        yield CLI_SMOKE, dispatch(repository, tag, CLI_SMOKE, **inputs)
    gui_id = dispatch(repository, tag, GUI, tag=tag, candidate=True)
    yield GUI, gui_id
    yield LAB, dispatch(repository, tag, LAB, app_run=str(gui_id), candidate=True)
    if not local_macos:
        yield MACOS_OS_GATE, dispatch(repository, tag, MACOS_OS_GATE)
    for workflow in MACOS_BUILD_GATES:
        yield workflow, dispatch(repository, tag, workflow)


def tagged_dispatches(repository: str, tag: str, sha: str) -> Iterator[dict[str, Any]]:
    page = 1
    while True:
        runs = api(
            f"repos/{repository}/actions/runs?branch={tag}&head_sha={sha}"
            f"&event=workflow_dispatch&per_page=100&page={page}"
        )["workflow_runs"]
        yield from runs
        if len(runs) < 100:
            return
        page += 1


def has_active_tagged_macos_run(repository: str, tag: str, sha: str) -> bool:
    paths = {f".github/workflows/{workflow}" for workflow in MACOS_WORKFLOWS}
    return any(
        run["path"] in paths and run["status"] != "completed"
        for run in tagged_dispatches(repository, tag, sha)
    )


def smoke_covers_macos_requirement(run: dict[str, Any], local_macos: bool) -> bool:
    title = run.get("display_title")
    return title == FULL_SMOKE_TITLE or (local_macos and title == NON_MACOS_SMOKE_TITLE)


def prior_smoke(
    repository: str, tag: str, sha: str, *, local_macos: bool
) -> tuple[int, int] | None:
    # CLI smoke has no dispatch inputs and produces no artifact used for publishing.
    for run in tagged_dispatches(repository, tag, sha):
        if (
            run["path"] == f".github/workflows/{CLI_SMOKE}"
            and run["status"] == "completed"
            and run.get("conclusion") == "success"
            and smoke_covers_macos_requirement(run, local_macos)
        ):
            run_id = run["id"]
            if type(run_id) is not int or run_id < 1:
                raise ValueError(f"{CLI_SMOKE} did not return a run ID")
            current = validated_run(repository, tag, sha, CLI_SMOKE, run_id)
            attempt = completed_attempt(current, CLI_SMOKE, run_id)
            if (
                attempt is None
                or attempt != run["run_attempt"]
                or current.get("display_title") != run["display_title"]
            ):
                raise ValueError(f"{CLI_SMOKE} run {run_id} changed during selection")
            print(
                f"Using successful {CLI_SMOKE} attempt {attempt}: "
                f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}",
                flush=True,
            )
            return run_id, attempt
    return None


def verify_smoke(
    repository: str,
    tag: str,
    sha: str,
    run_id: int,
    attempt: int,
    *,
    local_macos: bool = False,
) -> None:
    run = validated_run(repository, tag, sha, CLI_SMOKE, run_id)
    if completed_attempt(run, CLI_SMOKE, run_id) != attempt or not (
        smoke_covers_macos_requirement(run, local_macos)
    ):
        raise ValueError(f"{CLI_SMOKE} run {run_id} changed since validation")
    if local_macos and not macos_release_certified(repository, tag, sha, gh_api):
        raise ValueError(f"Local macOS certification for {tag} is no longer valid")


def preflight(repository: str, tag: str, sha: str) -> PreflightResult:
    if not re.fullmatch(RELEASE_TAG_PATTERN, tag) or not re.fullmatch(
        "[0-9a-f]{40}", sha
    ):
        raise ValueError("Expected a release tag and its full commit SHA")
    if has_active_tagged_macos_run(repository, tag, sha):
        print(f"Waiting for active macOS gates on {tag} before dispatching", flush=True)
        while has_active_tagged_macos_run(repository, tag, sha):
            time.sleep(30)
    local_macos = macos_release_certified(repository, tag, sha, gh_api)
    if local_macos:
        print(f"Using local macOS ARM64 certification for {tag} ({sha})", flush=True)
    smoke = prior_smoke(repository, tag, sha, local_macos=local_macos)
    macos = macos_dispatches(
        repository, tag, reuse_smoke=smoke is not None, local_macos=local_macos
    )
    macos_workflow, macos_id = next(macos)
    pending = {macos_workflow: macos_id}
    pending.update(
        (workflow, dispatch(repository, tag, workflow))
        for workflow in (*FULL_OS_GATES, *BUILD_GATES)
        if workflow not in MACOS_WORKFLOWS
    )
    gui_id: int | None = None
    gui_attempt: int | None = None
    artifact: int | None = None
    retried: dict[int, int] = {}
    while pending:
        macos_finished = False
        for workflow, run_id in list(pending.items()):
            run = validated_run(repository, tag, sha, workflow, run_id)
            current_attempt = run_attempt(run, workflow, run_id)
            if run_id in retried:
                previous = retried[run_id]
                if current_attempt == previous:
                    continue  # The failed-jobs rerun may not be visible yet.
                if current_attempt != previous + 1:
                    raise ValueError(f"{workflow} run {run_id} changed during retry")
            if (
                workflow in MACOS_WORKFLOWS
                and run["status"] == "completed"
                and run.get("conclusion") in ("failure", "cancelled")
                and run_id not in retried
                and (
                    job_id := unassigned_macos_job(repository, run_id, current_attempt)
                )
                is not None
            ):
                print(
                    f"{workflow} run {run_id}: retrying unassigned macOS job {job_id}",
                    flush=True,
                )
                latest = validated_run(repository, tag, sha, workflow, run_id)
                if (
                    latest["status"] != "completed"
                    or run_attempt(latest, workflow, run_id) != current_attempt
                ):
                    raise ValueError(f"{workflow} run {run_id} changed before retry")
                github(f"repos/{repository}/actions/jobs/{job_id}/rerun", {})
                retried[run_id] = current_attempt
                continue
            attempt = completed_attempt(run, workflow, run_id)
            if attempt is not None:
                del pending[workflow]
                if workflow == GUI:
                    gui_id = run_id
                    gui_attempt = attempt
                    artifact = release_artifact(repository, gui_id)
                elif workflow == CLI_SMOKE:
                    smoke = run_id, attempt
                if workflow == macos_workflow:
                    macos_finished = True
        if macos_finished and (next_gate := next(macos, None)):
            macos_workflow, next_id = next_gate
            pending[macos_workflow] = next_id
        if pending:
            time.sleep(30)
    if (
        gui_id is None
        or artifact is None
        or successful_attempt(repository, tag, sha, GUI, gui_id) != gui_attempt
        or release_artifact(repository, gui_id) != artifact
    ):
        raise ValueError("GUI distribution changed during preflight")
    if smoke is None:
        raise ValueError("CLI smoke did not complete during preflight")
    verify_smoke(repository, tag, sha, *smoke, local_macos=local_macos)
    return PreflightResult(gui_id, artifact, *smoke, local_macos)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument(
        "--verify-smoke", nargs=2, type=int, metavar=("RUN_ID", "ATTEMPT")
    )
    parser.add_argument(
        "--local-macos",
        action="store_true",
        help="Recheck the local macOS release certification.",
    )
    args = parser.parse_args()
    if args.local_macos and args.verify_smoke is None:
        parser.error("--local-macos requires --verify-smoke")
    try:
        if args.verify_smoke is not None:
            verify_smoke(
                args.repo,
                args.tag,
                args.sha,
                *args.verify_smoke,
                local_macos=args.local_macos,
            )
        else:
            result = preflight(args.repo, args.tag, args.sha)
            with args.output.open("a", encoding="utf-8") as output:
                for key, value in result._asdict().items():
                    output.write(f"{key}={str(value).lower()}\n")
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Release preflight API failed: {error.stderr}")
    except (KeyError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Release preflight failed: {error}\n")


if __name__ == "__main__":
    main()
