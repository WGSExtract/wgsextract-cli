"""Estimate macOS demand before GitHub exposes the routed jobs."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from scripts.ci_certifications import MACOS_PR_LAYERS, certifications
from scripts.ci_changes import glimpse2_routes, gui_ci_routes, routes
from scripts.ci_macos_routes import platform_code_relevant
from scripts.ci_select_tests import (
    macos_test_required,
    os_selection,
    ready_test_selection,
    select_tests,
)
from scripts.ci_test_shards import LANES

AREA = "pr_ci.yml"
RELEASE = "release.yml"
AREA_SHARDS = LANES["macos"].max_jobs
MAC_JOB_STATES = {"queued", "in_progress", "pending", "requested", "waiting"}
WORKFLOW_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
MAC_LABEL = re.compile(r"\bmacos-[a-zA-Z0-9][\w-]*")
LOCAL_CALL = re.compile(
    r"""\buses['"]?\s*:\s*['"]?\./\.github/workflows/([\w.-]+\.ya?ml)"""
)
PENDING_MAC_EXCLUSIONS = {
    "macos_aligner_promotion.yml": (
        "Ubuntu-only validation and publication; no reusable workflow calls."
    ),
    "os_tests.yml": "Reusable-only; the caller supplies and budgets the runner.",
}

# Keep these filters aligned with the standalone workflows' ready_for_review
# triggers. The area router doesn't run or certify these jobs.
READY_MAC = {
    "gui-ci.yml": (
        1,
        (
            "daemon/**",
            "gui/**",
            "tests/fixtures/read_set/**",
            "policy/**",
            "scripts/ancestry_reference/regions.py",
            "scripts/ci_gofmt.py",
            "scripts/gen_server_openapi.py",
            "scripts/installlab/gui/wgsextract-plan.json",
            "scripts/merge_builtin_strings.py",
            "src/wgsextract_cli/server/openapi.py",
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
            "gui/scripts/dev_setup.*",
            "gui/scripts/smoke-dev.py",
            "gui/scripts/check-new-shell.ps1",
            "gui/Makefile",
            "gui/make.ps1",
            "gui/pyproject.toml",
            "gui/uv.lock",
            "gui/.python-version",
            "gui/tools/precheck.py",
            "gui/tools/tasks.py",
            "gui/app/package.json",
            "gui/app/package-lock.json",
            "gui/app/tsconfig.json",
            "gui/next/package.json",
            "gui/next/package-lock.json",
            "gui/next/vite.config.js",
            "gui/next/scripts/dev.mjs",
            "gui/next/scripts/locale-catalogues.mjs",
            "gui/app/scripts/build-policy-bundle.mjs",
            "gui/app/scripts/build-server-contracts.mjs",
            "gui/app/scripts/build-web-assets.mjs",
            "gui/app/scripts/build-wgse-icons.mjs",
            "gui/app/scripts/bundle-metadata.mjs",
            "gui/app/scripts/dev.mjs",
            "gui/app/scripts/prepare-tauri-daemon.mjs",
            "gui/app/scripts/run-daemon.mjs",
            "gui/app/scripts/run-tauri.mjs",
            "gui/app/scripts/web-styles.mjs",
            "gui/app/scripts/wgsextractd-bin.mjs",
            "gui/app/web/packagers/tauri/**",
            "gui/examples/GitHelper/**",
            "gui/examples/WGSExtract/manifest.json",
            "scripts/gen_server_openapi.py",
            "daemon/go.mod",
            "daemon/go.sum",
            ".github/workflows/gui-dev-setup.yml",
            ".github/actions/setup-gui/**",
            ".github/actions/rust-cache/**",
            ".github/actions/apt-install/**",
        ),
        (),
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
        ),
        (),
    ),
    "dev_setup.yml": (
        1,
        (
            "scripts/dev_setup.sh",
            "scripts/dev_setup.ps1",
            "scripts/install_commit_hooks.py",
            "scripts/run_commit_hook.sh",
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
            ".github/workflows/glimpse2.yml",
            ".github/actions/setup-pixi/**",
            ".github/actions/compiler-cache/**",
            ".github/actions/apt-install/**",
        ),
        (),
    ),
    **{
        f"{name}.yml": (
            1,
            (
                f"packaging/{recipe}/**",
                f".github/workflows/{name}.yml",
                ".github/actions/setup-pixi/**",
            ),
            (),
        )
        for name, recipe in (
            ("fastvep", "fastvep"),
            ("vep_rs", "vep-rs"),
            ("mimalloc", "mimalloc"),
        )
    },
}


def workflow_name(run: dict[str, Any]) -> str:
    return str(run.get("path", "")).split("@", 1)[0].rsplit("/", 1)[-1]


def mac_job(job: dict[str, Any]) -> bool:
    return any(label.startswith("macos-") for label in job.get("labels") or ())


@dataclass(frozen=True)
class WorkflowInventory:
    known: frozenset[str]
    mac_capable: frozenset[str]

    def needs_fallback(self, name: str) -> bool:
        return name not in PENDING_MAC_EXCLUSIONS and (
            name in self.mac_capable or name not in self.known
        )


def workflow_inventory(directory: Path = WORKFLOW_DIR) -> WorkflowInventory:
    """Find possible Mac workflows without requiring a YAML package at admission."""
    calls: dict[str, set[str]] = {}
    mac_capable: set[str] = set()
    for path in (*directory.glob("*.yml"), *directory.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        # A dispatch input, matrix or reusable-workflow argument can supply
        # runs-on. Treat any mention outside full-line comments as a hint.
        source = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        calls[path.name] = set(LOCAL_CALL.findall(source))
        if MAC_LABEL.search(source):
            mac_capable.add(path.name)
    while True:
        expanded = mac_capable | {
            name
            for name, callees in calls.items()
            if any(callee in mac_capable or callee not in calls for callee in callees)
        }
        if expanded == mac_capable:
            return WorkflowInventory(frozenset(calls), frozenset(expanded))
        mac_capable = expanded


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
    repository: str,
    pull: dict[str, Any],
    api: Callable[[str], Any],
    *,
    check_certificate: bool,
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
        if gui_ci_routes(paths)["read_set_only"]:
            result.pop("gui-ci.yml", None)
        if "glimpse2.yml" in result and not glimpse2_routes(paths)["arm64"]:
            del result["glimpse2.yml"]
        cli = routes(paths)["cli"]
        affected = select_tests(paths)
        macos_required = macos_test_required(
            paths,
            affected,
            diff_relevant=any(
                file["status"] == "removed"
                or "patch" not in file
                or platform_code_relevant(file["filename"], file["patch"])
                for file in files
                if not file["filename"].endswith(".md")
            ),
        )
        tests = ready_test_selection(paths, affected)
        lanes = os_selection(
            paths,
            tests,
            cli=cli,
            macos_required=macos_required,
        )
        valid = (
            certifications(repository, {"pull_request": pull}, api)
            if check_certificate and (result or lanes["macos"])
            else set()
        )
        for workflow, layer in MACOS_PR_LAYERS.items():
            if layer in valid:
                result.pop(f"{workflow}.yml", None)
        if could_move(files) and lanes["macos"]:
            # Only the hosted merge tree can prove a pure move. Never assume
            # its separate hosted import/collection guard is certified.
            result[AREA] = AREA_SHARDS
        elif lanes["macos"] and "macos-arm64" not in valid:
            result[AREA] = AREA_SHARDS if cli else 1
        return result
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        return unknown


@dataclass(frozen=True)
class PendingRun:
    run: dict[str, Any]
    jobs: list[dict[str, Any]]
    mac_jobs: list[dict[str, Any]]
    area_jobs: Callable[[dict[str, Any]], int]
    slots: int

    def completed(self, name: str) -> bool:
        return any(
            job.get("name") == name and job.get("status") == "completed"
            for job in self.jobs
        )

    def failed(self, name: str) -> bool:
        return any(
            job.get("name") == name
            and job.get("status") == "completed"
            and job.get("conclusion") != "success"
            for job in self.jobs
        )


def unexpanded(count: int) -> Callable[[PendingRun], int]:
    return lambda state: 0 if state.mac_jobs else count


def pending_area(state: PendingRun) -> int:
    if (
        not str(state.run.get("display_title", "")).endswith("/ ready")
        or state.mac_jobs
        or state.completed("macos")
        or state.failed("changes")
        or any(job.get("name") == "Ready PR area checks" for job in state.jobs)
    ):
        return 0
    return state.area_jobs(state.run)


def pending_aligner(state: PendingRun) -> int:
    if state.failed("plan") or any(
        job.get("name", "").startswith("bench ") or job.get("name") == "bench"
        for job in state.jobs
    ):
        return 0
    # REST run records don't include the runner, tier or max-parallel inputs.
    # Budget the pool until the bench matrix (not just the build) is listed.
    return state.slots


def pending_install_lab(state: PendingRun) -> int:
    direct = int(not any(job.get("name") == "macos" for job in state.jobs))
    if state.failed("app-source") or any(
        job.get("name", "").startswith("macos-app") for job in state.jobs
    ):
        return direct
    # Until app-build resolves, the ARM64 installer is still possible.
    installer = not state.completed("app-build") and not any(
        job.get("name", "").startswith("app-build / ") for job in state.mac_jobs
    )
    return direct + int(installer) + 2


def pending_cli_smoke(state: PendingRun) -> int:
    # The workflow exposes skip-macos in its run-name, even before jobs exist.
    if (
        state.run.get("display_title")
        == "CLI package and benchmark smoke (Linux and Windows)"
    ):
        return 0
    return int(not state.mac_jobs)


def pending_glimpse2(state: PendingRun) -> int:
    return int(not state.mac_jobs and not state.completed("build-arm64"))


def pending_release_package(state: PendingRun) -> int:
    if state.mac_jobs:
        return 0
    # Run records omit dispatch inputs, so budget for a possible Intel publish job.
    return 2 if state.run.get("event") == "workflow_dispatch" else 1


PENDING_MAC = {
    **{workflow: unexpanded(slots) for workflow, (slots, _, _) in READY_MAC.items()},
    AREA: pending_area,
    "aligner_bench.yml": pending_aligner,
    "cli_smoke.yml": pending_cli_smoke,
    "compact_bwa_mem3.yml": unexpanded(1),
    "fastvep.yml": pending_release_package,
    "glimpse2.yml": pending_glimpse2,
    "gui-distribution.yml": unexpanded(2),
    "install_lab.yml": pending_install_lab,
    "macos_aligners.yml": unexpanded(1),
    "macos_ci.yml": unexpanded(AREA_SHARDS),
    "macos_clair3.yml": unexpanded(1),
    "macos_deepvariant.yml": unexpanded(1),
    "vep_rs.yml": pending_release_package,
    "warm_daemon_cache.yml": unexpanded(1),
}


def may_have_pending_mac(run: dict[str, Any], inventory: WorkflowInventory) -> bool:
    name = workflow_name(run)
    return name in PENDING_MAC or name == RELEASE or inventory.needs_fallback(name)


def pending_jobs(state: PendingRun, inventory: WorkflowInventory) -> int:
    name = workflow_name(state.run)
    rule = PENDING_MAC.get(name)
    if rule is None:
        return int(
            name != RELEASE and not state.mac_jobs and inventory.needs_fallback(name)
        )
    event = state.run.get("event")
    if event == "pull_request":
        if name != AREA and name not in READY_MAC:
            return 0
    elif event == "push" and name == "warm_daemon_cache.yml":
        return rule(state)
    elif event not in {"workflow_dispatch", "schedule"}:
        return 0
    return rule(state)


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
