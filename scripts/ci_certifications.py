"""Read writer attestations, failing closed on every unavailable trust signal."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

PLATFORMS = ("linux-x64", "linux-arm64", "macos-arm64", "macos-x64", "windows-x64")
CONTEXTS = {f"local-ci/{name}" for name in (*PLATFORMS, "generic")}
MACOS_PR_JOBS = {
    "glimpse2": "build-arm64",
    "mimalloc": "build",
    "fastvep": "build",
    "vep_rs": "build",
    "gui-rust": "rust",
    "gui-ci": "test",
    "gui-dev-setup": "setup",
    "dev_setup": "setup",
}
MACOS_PR_LAYERS = {
    workflow: f"macos/{workflow}/{job}" for workflow, job in MACOS_PR_JOBS.items()
}
ARTIFACT_BUILDS = {"glimpse2", "mimalloc", "fastvep", "vep_rs", "gui-dev-setup"}
BUILD_CONTEXTS = {f"local-ci/{layer}" for layer in MACOS_PR_LAYERS.values()}
# The sparse base checkout contains only this verifier. The import-closure
# test in test_ci_macos_pr_build.py checks the manifest against the worker.
MACOS_CERTIFIER_INPUTS = {
    ".github/actions": "tree",
    "pixi.toml": "blob",
    "pixi.lock": "blob",
    "scripts/__init__.py": "blob",
    "scripts/_ci_select_ast.py": "blob",
    "scripts/_ci_select_cli_groups.py": "blob",
    "scripts/_ci_select_constants.py": "blob",
    "scripts/_ci_select_graph.py": "blob",
    "scripts/_ci_select_scan.py": "blob",
    "scripts/_ci_select_verifiers.py": "blob",
    "scripts/ci_certifications.py": "blob",
    "scripts/ci_certify.py": "blob",
    "scripts/ci_certify_hosts.py": "blob",
    "scripts/ci_certify_inputs.py": "blob",
    "scripts/ci_certify_macos.py": "blob",
    "scripts/ci_certify_remote.py": "blob",
    "scripts/ci_certify_remote_worker.py": "blob",
    "scripts/ci_certify_setup.py": "blob",
    "scripts/ci_certify_ssh.py": "blob",
    "scripts/ci_changes.py": "blob",
    "scripts/ci_impact_results.py": "blob",
    "scripts/ci_macos_pr_build.py": "blob",
    "scripts/ci_macos_routes.py": "blob",
    "scripts/ci_moves.py": "blob",
    "scripts/ci_optional_tools.py": "blob",
    "scripts/ci_reference_store.py": "blob",
    "scripts/ci_release_gate.py": "blob",
    "scripts/ci_repository_paths.py": "blob",
    "scripts/ci_run_tests.py": "blob",
    "scripts/ci_scan_cache.py": "blob",
    "scripts/ci_select_tests.py": "blob",
    "scripts/ci_test_cache.py": "blob",
    "scripts/ci_test_dependencies.py": "blob",
    "scripts/ci_test_markers.py": "blob",
    "scripts/ci_test_tiers.py": "blob",
    "scripts/ci_worker_lease.py": "blob",
    "scripts/maintainer_git.py": "blob",
    "scripts/reference_store_paths.py": "blob",
}
BUILD_VERIFIER = ".github/workflows/verify-macos-build.yml"
MACOS_TEST_INPUTS = {
    ".github/workflows/pr_ci.yml",
    ".github/workflows/macos_ci.yml",
    ".github/workflows/os_tests.yml",
    ".github/workflows/nightly_guard.yml",
}
WRITERS = {"write", "maintain", "admin"}
RELEASE_MACOS = "macos-arm64"
RELEASE_TAG_PATTERN = r"v\d+\.\d+\.\d+"
ROUTED_PLATFORMS = {
    "ubuntu": "linux-x64",
    "macos": "macos-arm64",
    "windows": "windows-x64",
    "arm64": "linux-arm64",
}


def required_layers(
    lanes: dict[str, list[str] | str], *, optional_tools: bool
) -> set[str]:
    """Generic plus every routed host; optional tools are certified on Linux x64."""
    required = {"generic"}
    required.update(ROUTED_PLATFORMS[lane] for lane, tests in lanes.items() if tests)
    if optional_tools:
        required.add("linux-x64")
    return required


class CertificationTestFailure(subprocess.CalledProcessError):
    """A test runner produced a report containing failed tests."""


def post_status(
    repository: str,
    sha: str,
    name: str,
    state: str,
    description: str,
    *,
    target_url: str = "",
) -> None:
    subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repository}/statuses/{sha}",
            "-f",
            f"state={state}",
            "-f",
            f"context=local-ci/{name}",
            "-f",
            f"description={description}",
            *(["-f", f"target_url={target_url}"] if target_url else []),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=30,
    )


def publish_certification(
    repository: str,
    sha: str,
    name: str,
    operation: Callable[[], tuple[str, str]],
    post: Callable[[str, str, str, str, str], None] = post_status,
) -> tuple[str, str]:
    try:
        post(repository, sha, name, "pending", "Local certification running")
        summary, log = operation()
        post(repository, sha, name, "success", summary)
        return summary, log
    except BaseException as error:
        # A stopped process must never leave a pending or old green attestation.
        # SIGKILL/power loss is unavoidable; pending still fails closed.
        try:
            post(
                repository,
                sha,
                name,
                "failure" if isinstance(error, CertificationTestFailure) else "error",
                (
                    "Local tests failed; see out/certify"
                    if isinstance(error, CertificationTestFailure)
                    else "Not certified: setup/refusal/interruption; hosted CI covers this SHA"
                ),
            )
        except BaseException as cleanup:
            print(f"Unable to clear pending certification: {cleanup}", file=sys.stderr)
        raise


def gh_api(endpoint: str) -> Any:
    return json.loads(
        subprocess.check_output(
            ["gh", "api", endpoint], text=True, encoding="utf-8", timeout=30
        )
    )


def macos_release_description(tag: str, summary: str) -> str:
    return f"release {tag}: {summary}"


def commit_certifications(
    repository: str,
    sha: str,
    api: Callable[[str], Any] = gh_api,
    *,
    contexts: Collection[str] = CONTEXTS,
) -> dict[str, dict[str, Any]]:
    """Return contexts whose latest status is a canonical success by a writer on this commit."""
    valid: dict[str, dict[str, Any]] = {}
    try:
        combined = api(f"repos/{repository}/commits/{sha}/status?per_page=100")
        if combined.get("sha") != sha:
            return {}
        seen: set[str] = set()
        permissions: dict[str, str] = {}
        page = 1
        while True:
            statuses = api(
                f"repos/{repository}/commits/{sha}/statuses?per_page=100&page={page}"
            )
            for status in statuses:
                raw_context = status.get("context")
                if not isinstance(raw_context, str):
                    continue
                context = raw_context.lower()
                if context not in contexts or context in seen:
                    continue
                # GitHub treats context names as case-insensitive.
                seen.add(context)
                if raw_context != context or status.get("state") != "success":
                    continue
                # Status objects don't have a sha field; their API URL does.
                if not status.get("url", "").endswith(f"/statuses/{sha}"):
                    continue
                creator = (status.get("creator") or {}).get("login")
                if not creator:
                    continue
                if creator not in permissions:
                    permissions[creator] = api(
                        f"repos/{repository}/collaborators/{creator}/permission"
                    ).get("permission", "")
                if permissions[creator] in WRITERS:
                    valid[context.removeprefix("local-ci/")] = status
            if len(statuses) < 100:
                return valid
            page += 1
    except (
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return {}


def macos_release_certified(
    repository: str, tag: str, sha: str, api: Callable[[str], Any] = gh_api
) -> bool:
    status = commit_certifications(repository, sha, api).get(RELEASE_MACOS, {})
    description = status.get("description")
    return (
        isinstance(description, str)
        and re.fullmatch(
            re.escape(macos_release_description(tag, ""))
            + r".{1,25} [1-9]\d* pytest \d+s sha256:[0-9a-f]{64}",
            description,
        )
        is not None
    )


def macos_selection_url(repository: str, base: str, sha: str) -> str:
    # Unlike build recipes, the native test selection depends on the PR diff.
    return f"https://github.com/{repository}/compare/{base}...{sha}"


def eligible_macos_jobs(
    repository: str, base: str, sha: str, api: Callable[[str], Any] = gh_api
) -> set[str]:
    """Local setup substitutes for Actions only while its trusted inputs match."""

    def inputs(revision: str) -> dict[str, str]:
        tree = api(f"repos/{repository}/git/trees/{revision}?recursive=1")
        if tree.get("truncated") is not False:
            return {}
        expected = {
            **MACOS_CERTIFIER_INPUTS,
            BUILD_VERIFIER: "blob",
            **dict.fromkeys(MACOS_TEST_INPUTS, "blob"),
            **{f".github/workflows/{name}.yml": "blob" for name in MACOS_PR_JOBS},
        }
        return {
            item["path"]: item["sha"]
            for item in tree["tree"]
            if item["path"] in expected
            and item["type"] == expected[item["path"]]
            and isinstance(item["sha"], str)
            and re.fullmatch(r"[a-f0-9]{40}", item["sha"])
        }

    try:
        trusted, candidate = inputs(base), inputs(sha)
    except (
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return set()

    def unchanged(path: str) -> bool:
        return path in trusted and trusted[path] == candidate.get(path)

    if not all(map(unchanged, MACOS_CERTIFIER_INPUTS)):
        return set()
    eligible = set()
    if all(map(unchanged, MACOS_TEST_INPUTS)):
        eligible.add(RELEASE_MACOS)
    if unchanged(BUILD_VERIFIER):
        eligible.update(
            name for name in MACOS_PR_JOBS if unchanged(f".github/workflows/{name}.yml")
        )
    return eligible


def certifications(
    repository: str,
    event: dict[str, Any],
    api: Callable[[str], Any] = gh_api,
) -> set[str]:
    """Only the latest status per context, on a same-repository PR head, counts."""
    pr = event.get("pull_request", {})
    head = pr.get("head", {})
    if (
        not pr
        or (head.get("repo") or {}).get("full_name") != repository
        or not head.get("sha")
    ):
        return set()
    sha = head["sha"]
    try:
        base = pr.get("base", {}).get("sha")
        if not base:
            return set()
        verifier = f"repos/{repository}/contents/scripts/ci_certifications.py"
        trusted = api(f"{verifier}?ref={base}")
        candidate = api(f"{verifier}?ref={sha}")
        if (
            not isinstance(trusted.get("sha"), str)
            or not trusted["sha"]
            or trusted["sha"] != candidate.get("sha")
        ):
            return set()
        statuses = commit_certifications(
            repository, sha, api, contexts=CONTEXTS | BUILD_CONTEXTS
        )
        valid = set(statuses)
        # Two full unpadded base64url digests fit GitHub's 140-character limit.
        digest = r"[A-Za-z0-9_-]{43}"
        for build, layer in MACOS_PR_LAYERS.items():
            description = statuses.get(layer, {}).get("description")
            artifact = digest if build in ARTIFACT_BUILDS else "-"
            if not isinstance(description, str) or not re.fullmatch(
                rf"[a-z0-9][a-z0-9.-]{{0,23}} \d{{1,6}}s sha256:log={digest} art={artifact}",
                description,
            ):
                valid.discard(layer)
        native = statuses.get(RELEASE_MACOS, {})
        summary = native.get("description")
        if (
            native.get("target_url") != macos_selection_url(repository, base, sha)
            or not isinstance(summary, str)
            or not re.fullmatch(
                r"[a-z0-9][a-z0-9.-]{0,24} [1-9]\d* pytest \d+s sha256:[0-9a-f]{64}",
                summary,
            )
        ):
            valid.discard(RELEASE_MACOS)
        if RELEASE_MACOS in valid or valid.intersection(MACOS_PR_LAYERS.values()):
            eligible = eligible_macos_jobs(repository, base, sha, api)
            if RELEASE_MACOS not in eligible:
                valid.discard(RELEASE_MACOS)
            valid.difference_update(
                layer for name, layer in MACOS_PR_LAYERS.items() if name not in eligible
            )
        return valid
    except (
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return set()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--build", choices=MACOS_PR_JOBS)
    args = parser.parse_args()
    valid = certifications(
        args.repository, json.loads(args.event.read_text(encoding="utf-8"))
    )
    with args.output.open("a", encoding="utf-8") as stream:
        if args.build:
            certified = MACOS_PR_LAYERS[args.build] in valid
            stream.write(f"certified={str(certified).lower()}\n")
            return
        for name in (*PLATFORMS, "generic"):
            stream.write(f"{name.replace('-', '_')}={str(name in valid).lower()}\n")
    print("Writer-certified layers:", ", ".join(sorted(valid)) or "none")


if __name__ == "__main__":
    main()
