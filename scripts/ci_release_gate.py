"""Dispatch and verify the first-party release preflight for one tagged commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Collection, Iterator, Mapping
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import (  # noqa: E402
    RELEASE_TAG_PATTERN,
    commit_certifications,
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
# The REST API hides dispatch inputs, so gates whose inputs change what a run
# proves expose them in run-name. A rerun reuses a passed gate only if its
# title is the one the preflight's own dispatch gets. Default dispatches here
# have their own title because older tags name narrowed dispatches by default.
FULL_SUITE_TITLES = {
    "ubuntu_ci.yml": "CI Ubuntu: full suite",
    "windows_ci.yml": "CI Windows: full suite",
    "gkl_windows.yml": "GKL native Windows: shipped package",
    "gui-tauri-installer.yml": "GUI Tauri installer: x64",
}
# Successful runs on at most this many commits are compared per build gate.
BUILD_COMMITS_COMPARED = 50
MAX_UNASSIGNED_MACOS_RETRIES = 3


class BuildInputs(NamedTuple):
    paths: tuple[str, ...]  # Files, or folders ending in "/".
    excluded: tuple[str, ...] = ()

    def cover(self, path: str) -> bool:
        return (
            not path.endswith(".md")
            and any(
                path == p or (p.endswith("/") and path.startswith(p))
                for p in self.paths
            )
            and not any(path.startswith(p) for p in self.excluded)
        )


# These gates only build and test; the release ships none of their output. A
# successful run on any commit with the same build inputs proves the tag
# builds. Documentation (*.md) is not a build input.
MACOS_BUILD_INPUTS = {
    "macos_aligners.yml": BuildInputs(
        (
            "native/",
            "LICENSE",
            ".github/workflows/macos_aligners.yml",
            "scripts/macos-build/aligners.sh",
            "packaging/windows/native_paths.py",
            "packaging/windows/windows_manifest.py",
            "src/wgsextract_cli/core/windows_native_paths.py",
            "packaging/macos-aligners/",
            ".github/actions/setup-pixi/",
            "scripts/macos-build/common.sh",
            ".github/actions/compiler-cache/",
        ),
        ("native/deepvariant/", "native/clair3/"),
    ),
    "macos_deepvariant.yml": BuildInputs(
        (
            "native/deepvariant/",
            "native/tests/",  # Its smoke test sources native/tests/seeded_random.sh.
            "LICENSE",
            ".github/workflows/macos_deepvariant.yml",
            "scripts/macos-build/deepvariant.sh",
            "scripts/macos-build/common.sh",
            ".github/actions/compiler-cache/",
        )
    ),
    "macos_clair3.yml": BuildInputs(
        (
            "packaging/wgse-clair3/",
            "native/clair3/",
            "LICENSE",
            ".github/workflows/macos_clair3.yml",
            "scripts/macos-build/clair3.sh",
            ".github/actions/setup-pixi/",
        )
    ),
}


class PreflightResult(NamedTuple):
    gui_run: int
    gui_artifact: int
    smoke_run: int
    smoke_attempt: int
    local_macos: bool
    local_macos_builds: str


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


def required_gates(local_macos: bool) -> tuple[str, ...]:
    gates = (*FULL_OS_GATES, *BUILD_GATES, GUI, LAB)
    return tuple(gate for gate in gates if not (local_macos and gate == MACOS_OS_GATE))


def macos_dispatches(
    repository: str,
    tag: str,
    satisfied: dict[str, int],
    *,
    local_macos: bool,
    certified_builds: Collection[str] = (),
) -> Iterator[tuple[str, int]]:
    # Advance only after the previous run succeeds, so it has released its runners.
    if CLI_SMOKE not in satisfied:
        inputs = {"skip-macos": True} if local_macos else {}
        yield CLI_SMOKE, dispatch(repository, tag, CLI_SMOKE, **inputs)
    gui_id = satisfied.get(GUI)
    if gui_id is None:
        gui_id = dispatch(repository, tag, GUI, tag=tag, candidate=True)
        yield GUI, gui_id
    if LAB not in satisfied:
        yield LAB, dispatch(repository, tag, LAB, app_run=str(gui_id), candidate=True)
    for workflow in MACOS_WORKFLOWS:
        if workflow in required_gates(local_macos) and workflow not in (
            CLI_SMOKE,
            GUI,
            LAB,
            *satisfied,
            *certified_builds,
        ):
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


def gui_title(tag: str) -> str:
    return f"GUI distribution: {tag} (candidate)"


def lab_title(gui_run: int) -> str:
    return f"Install Lab: app run {gui_run} (candidate)"


def run_time(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def stable_success(
    repository: str, tag: str, sha: str, workflow: str, listed: dict[str, Any]
) -> tuple[int, int]:
    run_id = listed["id"]
    if type(run_id) is not int or run_id < 1:
        raise ValueError(f"{workflow} did not return a run ID")
    current = validated_run(repository, tag, sha, workflow, run_id)
    attempt = completed_attempt(current, workflow, run_id)
    if (
        attempt is None
        or attempt != listed["run_attempt"]
        or current.get("display_title") != listed["display_title"]
    ):
        raise ValueError(f"{workflow} run {run_id} changed during selection")
    print(
        f"Using successful {workflow} attempt {attempt}: "
        f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}",
        flush=True,
    )
    return run_id, attempt


def prior_gates(
    repository: str, tag: str, sha: str, *, local_macos: bool
) -> dict[str, tuple[int, int]]:
    """Select the run and attempt of each reusable passed dispatch of this tag."""
    passed: dict[str, list[dict[str, Any]]] = {}
    for run in tagged_dispatches(repository, tag, sha):
        if run["status"] == "completed" and run.get("conclusion") == "success":
            passed.setdefault(run["path"], []).append(run)

    def newest(workflow: str, title: str | None = None) -> dict[str, Any] | None:
        return next(
            (
                run
                for run in passed.get(f".github/workflows/{workflow}", [])
                if title is None or run.get("display_title") == title
            ),
            None,
        )

    chosen: dict[str, dict[str, Any]] = {}
    smoke = next(
        (
            run
            for run in passed.get(f".github/workflows/{CLI_SMOKE}", [])
            if smoke_covers_macos_requirement(run, local_macos)
        ),
        None,
    )
    if smoke is not None:
        chosen[CLI_SMOKE] = smoke
    for workflow in required_gates(local_macos):
        if workflow not in (CLI_SMOKE, GUI, LAB):
            listed = newest(workflow, FULL_SUITE_TITLES.get(workflow))
            if listed is not None:
                chosen[workflow] = listed
    # Prefer a GUI run whose Install Lab also passed; the publish step needs
    # the GUI run's unique, unexpired release artifact either way.
    for gui in passed.get(f".github/workflows/{GUI}", []):
        if gui.get("display_title") != gui_title(tag):
            continue
        try:
            release_artifact(repository, gui["id"])
        except ValueError as error:
            print(f"Not reusing {GUI} run {gui['id']}: {error}", flush=True)
            continue
        # Install Lab checks the GUI run when it starts, so it must have been
        # created after the GUI run's current attempt finished. A rerun resets
        # run_started_at but keeps jobs that passed in earlier attempts.
        lab = next(
            (
                run
                for run in passed.get(f".github/workflows/{LAB}", [])
                if run.get("display_title") == lab_title(gui["id"])
                and run_time(run["created_at"]) > run_time(gui["updated_at"])
            ),
            None,
        )
        if GUI not in chosen or lab is not None:
            chosen[GUI] = gui
            chosen.pop(LAB, None)
            if lab is not None:
                chosen[LAB] = lab
                break
    return {
        workflow: stable_success(repository, tag, sha, workflow, run)
        for workflow, run in chosen.items()
    }


def build_run_is_first_party_success(
    repository: str, workflow: str, run: dict[str, Any]
) -> bool:
    return (
        type(run.get("id")) is int
        and run["id"] > 0
        and (run.get("head_repository") or {}).get("full_name") == repository
        and run.get("path") == f".github/workflows/{workflow}"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and type(run.get("run_attempt")) is int
        and run["run_attempt"] > 0
        and re.fullmatch("[0-9a-f]{40}", str(run.get("head_sha"))) is not None
    )


def build_tree(repository: str, commit: str) -> list[dict[str, Any]]:
    tree = api(f"repos/{repository}/git/trees/{commit}?recursive=1")
    return tree["tree"] if tree["truncated"] is False else []


def build_input_hash(entries: list[dict[str, Any]], inputs: BuildInputs) -> str | None:
    files = sorted(
        f"{entry['path']}\0{entry['mode']}\0{entry['sha']}"
        for entry in entries
        if entry["type"] != "tree" and inputs.cover(entry["path"])
    )
    return hashlib.sha256("\n".join(files).encode()).hexdigest() if files else None


def build_input_hashes(repository: str, sha: str) -> dict[str, str]:
    entries = build_tree(repository, sha)
    return {
        workflow: digest
        for workflow, inputs in MACOS_BUILD_INPUTS.items()
        if (digest := build_input_hash(entries, inputs)) is not None
    }


def macos_build_description(workflow: str, digest: str, minos: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Expected a macOS build input SHA-256")
    if workflow == "macos_clair3.yml":
        valid = minos == "n/a"
    elif workflow in ("macos_aligners.yml", "macos_deepvariant.yml"):
        count, target = (4, 13) if workflow == "macos_aligners.yml" else (1, 14)
        versions = minos.split(",")
        valid = len(versions) == count and all(
            re.fullmatch(r"[0-9]{1,2}\.[0-9]{1,2}(?:\.[0-9]{1,2})?", version)
            and tuple(map(int, version.split("."))) <= (target, 0, 0)
            for version in versions
        )
    else:
        raise ValueError(f"Unknown macOS build gate: {workflow}")
    if not valid:
        raise ValueError(f"Invalid Mach-O minimum OS evidence for {workflow}: {minos}")
    return f"sha256:{digest} minos:{minos}"


def certified_build_gates(
    repository: str, sha: str, hashes: Mapping[str, str]
) -> set[str]:
    if not hashes:
        return set()
    names = {workflow.removesuffix(".yml"): workflow for workflow in hashes}
    statuses = commit_certifications(
        repository, sha, gh_api, contexts={f"local-ci/{name}" for name in names}
    )
    certified = set()
    for name, status in statuses.items():
        workflow = names[name]
        description = status.get("description")
        if not isinstance(description, str):
            continue
        minos = description.partition(" minos:")[2]
        try:
            expected = macos_build_description(workflow, hashes[workflow], minos)
        except ValueError:
            continue
        if description == expected:
            certified.add(workflow)
    return certified


def verify_local_build_gates(
    repository: str, sha: str, workflows: Collection[str]
) -> None:
    if not workflows:
        return
    hashes = build_input_hashes(repository, sha)
    verified = certified_build_gates(
        repository, sha, {name: hashes[name] for name in workflows if name in hashes}
    )
    if missing := set(workflows) - verified:
        raise ValueError(
            f"Local macOS build certification no longer valid: {sorted(missing)}"
        )


def satisfied_build_gates(repository: str, hashes: Mapping[str, str]) -> dict[str, int]:
    """Find passed first-party runs with the requested macOS build input hashes."""
    tree = cache(build_tree)
    satisfied: dict[str, int] = {}
    for workflow, wanted in hashes.items():
        inputs = MACOS_BUILD_INPUTS[workflow]
        runs = api(
            f"repos/{repository}/actions/workflows/{workflow}/runs"
            "?status=success&per_page=100"
        )["workflow_runs"]
        compared: set[str] = set()
        for run in runs:
            if not build_run_is_first_party_success(repository, workflow, run):
                continue
            commit = run["head_sha"]
            if commit not in compared and len(compared) == BUILD_COMMITS_COMPARED:
                break
            compared.add(commit)
            if build_input_hash(tree(repository, commit), inputs) != wanted:
                continue
            current = api(f"repos/{repository}/actions/runs/{run['id']}")
            if not build_run_is_first_party_success(repository, workflow, current) or (
                current["head_sha"],
                current["run_attempt"],
            ) != (commit, run["run_attempt"]):
                continue
            print(
                f"{workflow} is satisfied by successful run {run['id']} attempt "
                f"{run['run_attempt']} on {commit}, which has the same build "
                f"inputs: https://github.com/{repository}/actions/runs/{run['id']}"
                f"/attempts/{run['run_attempt']}",
                flush=True,
            )
            satisfied[workflow] = run["id"]
            break
        if workflow not in satisfied:
            print(f"{workflow}: no passed run has the same build inputs", flush=True)
    return satisfied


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
    # Reused runs of this tag are checked again below like new dispatches, and
    # must still be on the attempt that was selected.
    reused = prior_gates(repository, tag, sha, local_macos=local_macos)
    pending = {workflow: run_id for workflow, (run_id, _) in reused.items()}
    hashes = {}
    if set(MACOS_BUILD_GATES) - reused.keys():
        hashes = {
            workflow: digest
            for workflow, digest in build_input_hashes(repository, sha).items()
            if workflow not in reused
        }
    certified = certified_build_gates(repository, sha, hashes)
    for workflow in sorted(certified):
        print(
            f"Using local {workflow} certification (sha256:{hashes[workflow]})",
            flush=True,
        )
    built = satisfied_build_gates(
        repository,
        {name: digest for name, digest in hashes.items() if name not in certified},
    )
    macos = macos_dispatches(
        repository,
        tag,
        {**pending, **built},
        local_macos=local_macos,
        certified_builds=certified,
    )
    macos_workflow: str | None = None
    if (first_gate := next(macos, None)) is not None:
        macos_workflow, first_id = first_gate
        pending[macos_workflow] = first_id
    pending.update(
        (workflow, dispatch(repository, tag, workflow))
        for workflow in required_gates(local_macos)
        if workflow not in MACOS_WORKFLOWS and workflow not in pending
    )
    smoke: tuple[int, int] | None = None
    gui_id: int | None = None
    gui_attempt: int | None = None
    artifact: int | None = None
    retried: dict[int, tuple[int, int]] = {}
    while pending:
        macos_finished = False
        for workflow, run_id in list(pending.items()):
            run = validated_run(repository, tag, sha, workflow, run_id)
            current_attempt = run_attempt(run, workflow, run_id)
            if run_id in retried:
                previous_attempt, retry_count = retried[run_id]
                if current_attempt == previous_attempt:
                    continue  # The failed-jobs rerun may not be visible yet.
                if current_attempt != previous_attempt + 1:
                    raise ValueError(f"{workflow} run {run_id} changed during retry")
            else:
                retry_count = 0
            if (
                workflow in MACOS_WORKFLOWS
                and run["status"] == "completed"
                and run.get("conclusion") in ("failure", "cancelled")
                and retry_count < MAX_UNASSIGNED_MACOS_RETRIES
                and (
                    job_id := unassigned_macos_job(repository, run_id, current_attempt)
                )
                is not None
            ):
                print(
                    f"{workflow} run {run_id}: retrying unassigned macOS job {job_id} "
                    f"({retry_count + 1}/{MAX_UNASSIGNED_MACOS_RETRIES})",
                    flush=True,
                )
                latest = validated_run(repository, tag, sha, workflow, run_id)
                if (
                    latest["status"] != "completed"
                    or run_attempt(latest, workflow, run_id) != current_attempt
                ):
                    raise ValueError(f"{workflow} run {run_id} changed before retry")
                github(f"repos/{repository}/actions/jobs/{job_id}/rerun", {})
                retried[run_id] = (current_attempt, retry_count + 1)
                continue
            attempt = completed_attempt(run, workflow, run_id)
            if attempt is not None:
                if reused.get(workflow, (run_id, attempt)) != (run_id, attempt):
                    raise ValueError(f"{workflow} run {run_id} changed after selection")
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
    verify_local_build_gates(repository, sha, certified)
    return PreflightResult(
        gui_id, artifact, *smoke, local_macos, ",".join(sorted(certified))
    )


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
    parser.add_argument(
        "--local-macos-builds",
        default="",
        help="Recheck these local macOS build certifications.",
    )
    args = parser.parse_args()
    if (args.local_macos or args.local_macos_builds) and args.verify_smoke is None:
        parser.error("--local-macos and --local-macos-builds require --verify-smoke")
    try:
        if args.verify_smoke is not None:
            verify_smoke(
                args.repo,
                args.tag,
                args.sha,
                *args.verify_smoke,
                local_macos=args.local_macos,
            )
            if args.local_macos_builds:
                verify_local_build_gates(
                    args.repo, args.sha, args.local_macos_builds.split(",")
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
