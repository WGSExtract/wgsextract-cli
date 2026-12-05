"""Estimate macOS demand before GitHub exposes the routed jobs."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from fnmatch import fnmatchcase
from typing import Any

from scripts.ci_certifications import certifications
from scripts.ci_changes import routes
from scripts.ci_select_tests import os_selection, ready_test_selection, select_tests
from scripts.ci_test_shards import LANES

AREA = "pr_ci.yml"
RELEASE = "release.yml"
AREA_SHARDS = LANES["macos"].max_jobs
MAC_JOB_STATES = {"queued", "in_progress", "pending", "requested", "waiting"}

# Keep these filters aligned with the standalone workflows' ready_for_review
# triggers. The area router doesn't run or certify these jobs.
READY_MAC = {
    "gui-ci.yml": (
        1,
        (
            "gui/**",
            "scripts/gen_server_openapi.py",
            "scripts/installlab/gui/wgsextract-plan.json",
            "src/wgsextract_cli/server/http_api.py",
            "src/wgsextract_cli/server/transport*.py",
            "src/wgsextract_cli/core/output_schema.py",
            ".github/workflows/gui-*.yml",
            ".github/actions/**",
        ),
        ("gui/mockups/**", "gui/site_src/**", "gui/site/**"),
    ),
    "gui-dev-setup.yml": (
        1,
        (
            "gui/**",
            ".github/workflows/gui-dev-setup.yml",
            ".github/actions/apt-install/**",
        ),
        ("gui/mockups/**", "gui/site_src/**", "gui/site/**", "gui/scripts/*site*.py"),
    ),
    "gui-rust.yml": (
        1,
        (
            "gui/app/web/packagers/tauri/**",
            "gui/tools/tasks.py",
            ".github/workflows/gui-rust.yml",
            ".github/actions/setup-gui/**",
            ".github/actions/rust-cache/**",
            ".github/actions/apt-install/**",
            ".github/actions/download-cache/**",
        ),
        (),
    ),
    "dev_setup.yml": (
        1,
        (
            "scripts/dev_setup.sh",
            "scripts/dev_setup.ps1",
            "scripts/bootstrap_windows_prereqs.ps1",
            "justfile",
            "pixi.toml",
            "pixi.lock",
            ".pre-commit-config.yaml",
            ".github/workflows/dev_setup.yml",
        ),
        (),
    ),
    "glimpse2.yml": (
        1,
        (
            "packaging/glimpse2/**",
            "packaging/glimpse2-arm64/**",
            "packaging/windows/**",
            "tests/fixtures/imputation_hg002/**",
            "tests/test_imputation.py",
            ".github/workflows/glimpse2.yml",
            ".github/actions/setup-pixi/**",
            ".github/actions/compiler-cache/**",
            ".github/actions/apt-install/**",
        ),
        (),
    ),
    **{
        f"{name}.yml": (
            slots,
            (
                f"packaging/{recipe}/**",
                f".github/workflows/{name}.yml",
                ".github/actions/setup-pixi/**",
            ),
            (),
        )
        for name, recipe, slots in (
            ("fastvep", "fastvep", 2),
            ("vep_rs", "vep-rs", 2),
            ("mimalloc", "mimalloc", 1),
        )
    },
}
DISPATCH_MAC = {
    **{workflow: slots for workflow, (slots, _, _) in READY_MAC.items()},
    "aligner_bench.yml": 2,
    "cli_smoke.yml": 1,
    "gui-distribution.yml": 2,
    "install_lab.yml": 4,
    "macos_aligners.yml": 1,
    "macos_ci.yml": AREA_SHARDS,
    "macos_clair3.yml": 1,
    "macos_deepvariant.yml": 1,
}


def workflow_name(run: dict[str, Any]) -> str:
    return str(run.get("path", "")).split("@", 1)[0].rsplit("/", 1)[-1]


def mac_job(job: dict[str, Any]) -> bool:
    return any(label.startswith("macos-") for label in job.get("labels") or ())


def could_move(files: list[dict[str, Any]]) -> bool:
    def source(path: str) -> bool:
        return path.startswith("src/wgsextract_cli/") and path.endswith(".py")

    return any(
        file["status"] == "renamed"
        and source(file["previous_filename"])
        and source(file["filename"])
        and file.get("changes", 0) == 0
        for file in files
    ) or all(
        any(file["status"] == status and source(file["filename"]) for file in files)
        for status in ("removed", "added")
    )


def forecast(
    repository: str, pull: dict[str, Any], api: Callable[[str], Any]
) -> dict[str, int]:
    """Use the exact base/head diff and the same selector and trust rules as ready CI."""
    unknown = {AREA: AREA_SHARDS, **{name: spec[0] for name, spec in READY_MAC.items()}}
    try:
        base, head = pull["base"]["sha"], pull["head"]["sha"]
        diff = api(f"repos/{repository}/compare/{base}...{head}?per_page=1")
        files = diff["files"]
        # GitHub caps compare at 300 files, including on its first page.
        if len(files) >= 300:
            return unknown
        paths = sorted(
            {
                path
                for file in files
                for path in (file["filename"], file.get("previous_filename"))
                if path
            }
        )
        result = {
            name: slots
            for name, (slots, includes, excludes) in READY_MAC.items()
            if pull["base"].get("ref") == "main"
            and any(
                not path.endswith(".md")
                and any(fnmatchcase(path, pattern) for pattern in includes)
                and not any(fnmatchcase(path, pattern) for pattern in excludes)
                for path in paths
            )
        }
        cli = routes(paths)["cli"]
        tests = ready_test_selection(paths, select_tests(paths))
        lanes = os_selection(paths, tests, cli=cli)
        if could_move(files):
            # Only the hosted merge tree can prove a pure move. Never assume
            # its separate hosted import/collection guard is certified.
            result[AREA] = AREA_SHARDS
        elif lanes["macos"] and "macos-arm64" not in certifications(
            repository, {"pull_request": pull}, api
        ):
            result[AREA] = AREA_SHARDS if cli else 1
        return result
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        return unknown


def pending_jobs(
    run: dict[str, Any],
    jobs: list[dict[str, Any]],
    mac_jobs: list[dict[str, Any]],
    area_jobs: Callable[[dict[str, Any]], int],
) -> int:
    name = workflow_name(run)
    if mac_jobs:
        if name == "install_lab.yml" and not any(
            job.get("name", "").startswith("macos-app") for job in mac_jobs
        ):
            # The direct Mac lane can start while Linux is still resolving
            # the app artifacts for the two later macos-app jobs.
            return 2
        if name == "aligner_bench.yml" and not any(
            job.get("name", "").startswith("bench ") for job in mac_jobs
        ):
            return DISPATCH_MAC[name]
        return 0
    if run.get("event") == "pull_request":
        if name == AREA:
            if not str(run.get("display_title", "")).endswith("/ ready"):
                return 0
            if any(
                job.get("name") == "Ready PR area checks"
                or job.get("name") == "changes"
                and job.get("status") == "completed"
                and job.get("conclusion") != "success"
                for job in jobs
            ):
                return 0
            return area_jobs(run)
        return READY_MAC.get(name, (0, (), ()))[0]
    if run.get("event") in {"workflow_dispatch", "schedule"}:
        return DISPATCH_MAC.get(name, 0)
    return 0


def release_has_pending_mac(run: dict[str, Any], jobs: list[dict[str, Any]]) -> bool:
    if workflow_name(run) != RELEASE:
        return False
    # Release dispatches several separate Mac-using child runs sequentially.
    # Reserve the gap between them as well, without changing any release gate.
    return not any(
        job.get("status") == "completed"
        and (
            job.get("name") == "preflight"
            or job.get("name") in {"resolve", "verify"}
            and job.get("conclusion") != "success"
        )
        for job in jobs
    )
