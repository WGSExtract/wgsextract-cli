#!/usr/bin/env python3
"""Route PRs using the complete git diff, including both sides of renames."""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
import time
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import ci_scan_cache  # noqa: E402
from scripts.ci_certifications import PLATFORMS, required_layers  # noqa: E402
from scripts.ci_macos_routes import macos_diff_relevant  # noqa: E402
from scripts.ci_moves import select_moves  # noqa: E402
from scripts.ci_optional_tools import routed_suites  # noqa: E402
from scripts.ci_repository_paths import git_ci_policy_tests, violations  # noqa: E402
from scripts.ci_select_tests import (  # noqa: E402
    SMOKE_TESTS,
    ci_path,
    ci_policy_tests,
    ci_test_targets,
    macos_test_required,
    os_selection,
    package_smoke_required,
    ready_test_selection,
    select_tests,
)
from scripts.ci_test_dependencies import (  # noqa: E402
    DOCS_ONLY_SCRIPTS,
    DOCS_TEST_MODULES,
    GENERATED_DOCS,
    ROOT,
    SITE_SOURCE_VALIDATORS,
    docs_test_targets,
    repository_guard_targets,
    structural_test_targets,
    target_exists,
    test_inputs,
)
from scripts.ci_test_tiers import QUEUE_SMOKE_TESTS  # noqa: E402

HELP_BUDGET_TEST = "tests/test_cli_help.py::test_help_stays_token_efficient"
SITE_PREFIXES = (
    "site/",
    "site_src/",
    "gui/site_src/",
    "gui/mockups/",
    "gui/next/src/routes/learn/",
    "gui/app/shared/generated/policy-bundle.ts",
    "gui/app/shared/policy.ts",
    "gui/next/src/components/position-floating-panel.ts",
    "gui/next/src/desktop-api.ts",
    "gui/next/src/guided/dna-test.ts",
    "gui/next/src/guided/hirisplex-s.ts",
    "gui/next/src/guided/microarray-formats.ts",
    "gui/next/src/guided/operations.ts",
    "gui/next/src/jobs/consent.ts",
    "gui/next/src/jobs/format.ts",
    "gui/next/src/jobs/origin.ts",
    "gui/next/src/json.ts",
    "gui/next/src/locale.ts",
    "gui/next/src/router.ts",
    "gui/next/src/sha256.ts",
    "gui/next/src/slugs.ts",
    "gui/next/src/tasks/registry.ts",
    "gui/next/src/tasks/routes.ts",
    "gui/next/src/tools/choice-labels.ts",
    "gui/next/src/tools/field-labels.ts",
    "gui/next/src/tools/operation-field-copy.ts",
    "gui/next/src/tools/recipe-copy.ts",
    "gui/next/src/tools/schema.ts",
    "gui/next/src/icons/wgse/",
)
SITE_SCRIPTS = (
    "scripts/build_site.py",
    "scripts/build_docs_html.py",
    "scripts/build_mockup_previews.py",
    "scripts/update_site_release.py",
    "gui/scripts/build_site.py",
    "tests/fixtures/site_urls_2871.txt",
    "gui/next/scripts/build-learn-site.mjs",
    "gui/next/scripts/locale-catalogues.mjs",
    "gui/next/scripts/lucide-direct.mjs",
    "gui/next/src/styles/v2-tokens.css",
    "gui/next/package.json",
    "gui/next/package-lock.json",
    "gui/resources/BuiltinStrings/strings.en.toml",
    *SITE_SOURCE_VALIDATORS,
)
INSTALL_FILES = {
    "pixi.toml",
    "pixi.lock",
    "pyproject.toml",
    "install.sh",
    "install_windows.bat",
    "uninstall.sh",
    "uninstall_windows.bat",
    "scripts/bootstrap_windows_prereqs.ps1",
    "scripts/windows_install_layout.ps1",
    "scripts/windows_pixi_install.ps1",
    "scripts/build_package_artifacts.py",
    "scripts/gen_server_openapi.py",
    "scripts/package_smoke.py",
    "src/wgsextract_cli/main.py",
    "src/wgsextract_cli/__main__.py",
    "gui/tools/tasks.py",
    ".github/workflows/install_lab.yml",
    ".github/workflows/gui-rust.yml",
}


def setup_checks(paths: list[str]) -> bool:
    return any(
        not path.endswith(".md")
        and (
            path.startswith(
                (
                    "packaging/",
                    "gui/",
                    ".github/",
                    "scripts/installlab/",
                    "src/wgsextract_cli/cli/",
                )
            )
            or path in INSTALL_FILES
            or path.startswith(("scripts/test_install", "scripts/dev_setup"))
        )
        for path in paths
    )


def queue_windows_required(
    paths: list[str], removed_ci_tests: frozenset[str] = frozenset()
) -> bool:
    """Code and uncertain runtime inputs require Windows, even without consumers."""
    return any(
        not path.endswith(".md")
        and not ci_path(path, removed_ci_tests)
        and path not in GENERATED_DOCS
        and path not in DOCS_ONLY_SCRIPTS
        and path not in DOCS_TEST_MODULES
        and not path.startswith(("gui/", "native/", "site/", "site_src/"))
        for path in paths
    )


def queue_runners(
    paths: list[str],
    lanes: dict[str, list[str] | str],
    *,
    cli: bool,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Keep the queue's broad merge checks to Linux and relevant Windows code."""
    runtime = cli or queue_windows_required(paths, removed_ci_tests)
    return [
        runner
        for lane, runner in (("ubuntu", "ubuntu-latest"), ("windows", "windows-latest"))
        if runtime or lanes[lane]
    ]


def queue_test_targets(paths: list[str], *, repository: Path = ROOT) -> list[str]:
    # Queued CLI lanes run no targets, so the merged tree's repository-wide scan
    # must run here (#2425).
    tests = (
        set(QUEUE_SMOKE_TESTS)
        | structural_test_targets(paths, repository=repository)
        | set(repository_guard_targets(paths, repository=repository))
    )
    if any(
        (path.startswith("src/wgsextract_cli/") and path.endswith(".py"))
        or path == HELP_BUDGET_TEST.split("::")[0]
        for path in paths
    ):
        tests.add(HELP_BUDGET_TEST)
    return sorted(test for test in tests if target_exists(test, repository))


def ready_optional_tests(
    paths: list[str],
    affected: list[str] | str,
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    return routed_suites(
        paths,
        select_tests(
            paths,
            repository=repository,
            known_only=True,
            removed_ci_tests=removed_ci_tests,
        )
        if affected == "all"
        else affected,
        repository=repository,
    )


def site_validation(paths: list[str]) -> bool:
    return any(
        path.startswith(("site_src/", "gui/site_src/"))
        or path in SITE_SOURCE_VALIDATORS
        or path in {"README.md", "gui/README.md"}
        or (
            path.endswith(".md")
            and path.startswith(("docs/", "gui/docs/", "gui/devdocs/"))
            and not path.startswith(
                ("docs/release-notes/unreleased/", "gui/docs/changelog/unreleased/")
            )
        )
        for path in paths
    )


def documentation_targets(
    paths: list[str], tests: list[str] | str, *, repository: Path = ROOT
) -> list[str]:
    targets = docs_test_targets(paths, repository=repository)
    if isinstance(tests, list):
        targets += sorted(
            test
            for test in (set(tests) & DOCS_TEST_MODULES) - set(targets)
            if target_exists(test, repository)
        )
    return targets


_GLOB_META = ("*", "?", "[")
_TEST_INPUT_INDEX: dict[
    int,
    tuple[
        dict[str, frozenset[str]],
        dict[str, frozenset[str]],
        tuple[tuple[str, frozenset[str]], ...],
    ],
] = {}


def _test_input_readers(path: str, repository: Path) -> set[str]:
    inputs = test_inputs(repository)
    key = id(inputs)
    cached = _TEST_INPUT_INDEX.get(key)
    if cached is None or cached[0] is not inputs:
        exact: dict[str, frozenset[str]] = {}
        globs: list[tuple[str, frozenset[str]]] = []
        for pattern, modules in inputs.items():
            if any(char in pattern for char in _GLOB_META):
                globs.append((pattern, modules))
            else:
                exact[pattern] = modules
        cached = (inputs, exact, tuple(globs))
        _TEST_INPUT_INDEX[key] = cached
    _, exact, glob_patterns = cached
    readers: set[str] = set()
    if direct := exact.get(path):
        readers.update(direct)
    for pattern, modules in glob_patterns:
        if path == pattern or fnmatch.fnmatchcase(path, pattern):
            readers.update(modules)
    return readers


def routes(
    paths: list[str],
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> dict[str, bool]:
    result = dict.fromkeys(("cli", "docs", "native", "site"), False)
    policy_tests = set(
        ci_test_targets(paths, repository=repository, removed_ci_tests=removed_ci_tests)
    )
    guards = set(repository_guard_targets(paths, repository=repository))
    for path in paths:
        if ci_path(path, removed_ci_tests, repository=repository):
            continue
        if path.endswith(".md") or path in GENERATED_DOCS:
            continue
        docs_python = (
            path in DOCS_ONLY_SCRIPTS
            or (
                path.startswith(("scripts/ci_", "scripts/_ci_select_"))
                and path.endswith(".py")
            )
            or path in DOCS_TEST_MODULES
        )
        readers = _test_input_readers(path, repository)
        # Non-Markdown test inputs still take precedence over area exclusions.
        uncovered = readers - DOCS_TEST_MODULES - policy_tests - guards
        if uncovered or (path.endswith(".py") and not docs_python):
            result["cli"] = True
        if (
            path.startswith(SITE_PREFIXES)
            or path in SITE_SCRIPTS
            or (
                path.startswith(("scripts/site_", "gui/scripts/site_"))
                and path.endswith(".py")
            )
        ):
            result["site"] = True
            continue
        if docs_python:
            continue
        if path.startswith("native/"):
            result["native"] = True
            continue
        if path.startswith("gui/"):
            continue
        if path.startswith(".github/workflows/gui-"):
            continue
        # Unknown paths deliberately fail open to the full CLI matrix.
        result["cli"] = True
    tests = select_tests(
        paths, repository=repository, removed_ci_tests=removed_ci_tests
    )
    covered = policy_tests | {
        target.split("::")[0]
        for target in documentation_targets(paths, tests, repository=repository)
    }
    # Every change selects the repository guards; alone they need no CLI lane.
    product = set(tests) - guards if tests != "all" else set()
    result["cli"] = (
        tests == "all" or bool(product) and (result["cli"] or bool(product - covered))
    )
    result["docs"] = bool(
        documentation_targets(paths, tests, repository=repository)
        if not result["cli"]
        else []
    ) or (site_validation(paths) and not result["site"])
    return result


GUI_NEXT_BROWSER_INDEPENDENT_PREFIXES = (
    "docs/",
    "gui/app/web/packagers/tauri/",
    "gui/app/web/src/server/",
    "gui/devdocs/",
    "gui/docs/",
    "gui/examples/",
    "gui/mockups/",
    "gui/scripts/",
    "gui/site/",
    "gui/site_src/",
    "gui/tools/",
    "native/",
    "packaging/",
    "scripts/installlab/",
    "site/",
    "site_src/",
    "tests/",
)
GUI_NEXT_BROWSER_INDEPENDENT_FILES = frozenset(
    {
        "gui/.python-version",
        "gui/Makefile",
        "gui/make.ps1",
        "gui/pyproject.toml",
        "gui/uv.lock",
        "gui/app/scripts/capture-docs-screenshot.mjs",
        "gui/app/scripts/node-test-tracker.mjs",
        "gui/app/scripts/run-node-tests.mjs",
        "gui/app/scripts/test-workers.mjs",
        "gui/app/scripts/verify-desktop-interactions.mjs",
        "gui/app/scripts/verify-gene-page.mjs",
        "gui/app/scripts/verify-genome-viewer.mjs",
        "gui/app/scripts/verify-viewer-jobs.mjs",
        "gui/app/scripts/verify-viewer-library.mjs",
        "gui/app/scripts/verify-viewer-memory.mjs",
        "gui/app/scripts/verify-viewer-offline.mjs",
        "gui/app/scripts/verify-viewer-parity.mjs",
        "gui/app/scripts/verify-viewer-popups.mjs",
        "gui/app/scripts/viewer-process-groups.mjs",
        "gui/app/scripts/viewer-verification-process.mjs",
        "justfile",
        "pixi.lock",
        "pixi.toml",
        "pyproject.toml",
        "scripts/merge_builtin_strings.py",
        ".pre-commit-config.yaml",
        ".github/workflows/gui-dev-setup.yml",
        ".github/workflows/gui-distribution.yml",
        ".github/workflows/gui-rust.yml",
        ".github/workflows/gui-tauri-installer.yml",
    }
)
# Only tests/web-path-picker.browser.mjs starts wgsextractd (enforced by
# tests/test_workflow_paths.py); daemon-only diffs run just that browser test.
GUI_NEXT_BROWSER_DAEMON_PREFIXES = ("daemon/",)
GUI_NEXT_BROWSER_DAEMON_FILES = frozenset(
    {
        "gui/app/scripts/wgsextractd-bin.mjs",
        "gui/app/scripts/offline-verification-settings.mjs",
    }
)
GUI_NEXT_BROWSER_SERVER_FILES = frozenset(
    {
        "src/wgsextract_cli/core/output_schema.py",
        "src/wgsextract_cli/server/openapi.py",
    }
)
GUI_NEXT_BROWSER_SCRIPT_FILES = frozenset(
    {
        "scripts/ancestry_reference/regions.py",
        "scripts/gen_server_openapi.py",
    }
)


def gui_ci_routes(paths: list[str]) -> dict[str, bool]:
    """Select GUI CI jobs for a PR diff; fail open to next_browser on unknown paths."""
    workflows = any(
        path.startswith(".github/") or path == "scripts/validate_github_actions.py"
        for path in paths
    )
    next_browser = False
    daemon_touched = False
    for path in paths:
        if path.endswith(".md"):
            continue
        if path in GUI_NEXT_BROWSER_INDEPENDENT_FILES or path.startswith(
            GUI_NEXT_BROWSER_INDEPENDENT_PREFIXES
        ):
            continue
        if path.startswith("gui/app/tests/") and not path.startswith(
            "gui/app/tests/support/"
        ):
            continue
        if path.startswith("src/wgsextract_cli/") and not (
            path in GUI_NEXT_BROWSER_SERVER_FILES
            or (
                path.startswith("src/wgsextract_cli/server/transport")
                and path.endswith(".py")
            )
        ):
            continue
        if path.startswith("scripts/") and path not in GUI_NEXT_BROWSER_SCRIPT_FILES:
            continue
        if path in GUI_NEXT_BROWSER_DAEMON_FILES or path.startswith(
            GUI_NEXT_BROWSER_DAEMON_PREFIXES
        ):
            daemon_touched = True
            continue
        # Fail open for gui/next, gui/app sources/scripts/locks, gui/resources,
        # policy, contracts, gui-ci.yml, setup-gui actions, or unknowns.
        next_browser = True
        break
    return {
        "workflows": workflows,
        "next_browser": next_browser,
        "next_browser_daemon_only": daemon_touched and not next_browser,
        # Only a complete fixture-only diff may replace the existing GUI jobs.
        # Empty, mixed and unknown inputs use the full GUI route, even when
        # only the fixtures caused this workflow to start.
        "read_set_only": bool(paths)
        and all(path.startswith("tests/fixtures/read_set/") for path in paths),
    }


# Proven non-qualification paths that never affect Windows ARM64 package builds
# or candidate staging (#2292). Every other path (including windows_arm64.py,
# restore_pixi_hashes.py, packaging/**, native/**, scripts/**, src/**, actions,
# and any unknown path) fails open to full 15-recipe qualification.
WINDOWS_ARM64_NON_PACKAGE_PREFIXES = (
    "contracts/",
    "daemon/",
    "docs/",
    "gui/",
    "policy/",
    "site/",
    "site_src/",
    "tests/",
)
WINDOWS_ARM64_NON_PACKAGE_FILES = frozenset(
    {
        ".git-blame-ignore-revs",
        ".pre-commit-config.yaml",
        "NOTICE",
        "justfile",
        "packaging/windows-arm64/python313-dev-wheels.in",
        "packaging/windows-arm64/python313-dev-wheels.txt",
        ".github/workflows/auto_merge_watch.yml",
        ".github/workflows/ci_weekly_reports.yml",
        ".github/workflows/codeql.yml",
        ".github/workflows/copilot_review_collaborators.yml",
        ".github/workflows/gitleaks.yml",
        ".github/workflows/gui-ci.yml",
        ".github/workflows/gui-dev-setup.yml",
        ".github/workflows/gui-rust.yml",
        ".github/workflows/pages.yml",
        ".github/workflows/pr_ci.yml",
        ".github/workflows/priority_collaborator_prs.yml",
        ".github/workflows/rerun_lost_runners.yml",
        ".github/workflows/selector_misses.yml",
    }
)


def windows_arm64_routes(paths: list[str]) -> dict[str, bool]:
    """Gate full 15-recipe Windows ARM64 rebuilds to qualification inputs (#2292).

    Only proven test-only, docs, and non-ARM64 areas skip package rebuilds (and
    still run native Windows ARM64 Python tests on windows-11-arm). Every real
    qualification input (including src/wgsextract_cli/core/windows_arm64.py,
    scripts/restore_pixi_hashes.py, packaging/**, native/**, scripts/**, src/**,
    .github/actions/**, unknown workflows, windows_arm64.yml, and unknown paths)
    fails open.
    """
    build_packages = False
    for path in paths:
        if path.endswith(".md"):
            continue
        if path in WINDOWS_ARM64_NON_PACKAGE_FILES or path.startswith(
            WINDOWS_ARM64_NON_PACKAGE_PREFIXES
        ):
            continue
        # Fail open for any qualification input or unknown path/workflow.
        build_packages = True
        break
    return {"build_packages": build_packages}


def glimpse2_routes(paths: list[str]) -> dict[str, bool]:
    """Split GLIMPSE2 recipe changes while retaining shared build triggers."""
    inputs = [path for path in paths if not path.endswith(".md")]
    shared = any(
        path in {".github/workflows/glimpse2.yml", "packaging/windows/upstream.yaml"}
        or path.startswith(
            (
                ".github/actions/setup-pixi/",
                ".github/actions/compiler-cache/",
                ".github/actions/apt-install/",
                "tests/fixtures/imputation_hg002/",
            )
        )
        for path in inputs
    )
    return {
        "win64": shared
        or any(
            path.startswith(("packaging/glimpse2/", "packaging/windows/"))
            for path in inputs
        ),
        "arm64": shared
        or any(path.startswith("packaging/glimpse2-arm64/") for path in inputs),
    }


def changed_entries(
    base: str, head: str, *, two_dot: bool = False
) -> list[tuple[str, str]]:
    rev_range = [base, head] if two_dot else [f"{base}...{head}"]
    changed = subprocess.check_output(
        ["git", "diff", "--name-status", "--no-renames", "-z", *rev_range, "--"]
    )
    fields = changed.decode().rstrip("\0").split("\0") if changed else []
    return list(zip(fields[::2], fields[1::2], strict=True))


def removed_ci_policy_tests(
    base: str, head: str, entries: list[tuple[str, str]]
) -> frozenset[str]:
    # A removal retains its policy lane even though the current tree has no marker.
    removed_paths = [path for status, path in entries if status == "D"]
    if not removed_paths:
        return frozenset()
    merge_base = subprocess.check_output(
        ["git", "merge-base", base, head], text=True
    ).strip()
    return git_ci_policy_tests(merge_base, removed_paths)


def main() -> None:
    started = time.perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ready", action="store_true")
    mode.add_argument("--queue", action="store_true")
    mode.add_argument("--gui", action="store_true")
    mode.add_argument("--windows-arm64", action="store_true")
    mode.add_argument("--glimpse2", action="store_true")
    parser.add_argument(
        "--certified", nargs="*", choices=(*PLATFORMS, "generic"), default=[]
    )
    parser.add_argument(
        "--print-tests",
        action="store_true",
        help="Print only JSON test files or all for the diff.",
    )
    parser.add_argument(
        "--scan-cache",
        type=Path,
        help="Directory for content-keyed AST/test-input scan cache.",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        help="Append routing duration summary to this file (e.g. GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.scan_cache is not None:
        ci_scan_cache.DIRECTORY = args.scan_cache.resolve()
    job_router = None
    if args.gui:
        job_router = gui_ci_routes
    elif args.windows_arm64:
        job_router = windows_arm64_routes
    elif args.glimpse2:
        job_router = glimpse2_routes
    if job_router:
        entries = changed_entries(args.base, args.head, two_dot=True)
        paths = [path for _, path in entries]
        selected_routes = job_router(paths)
        output = "".join(
            f"{key}={str(value).lower()}\n" for key, value in selected_routes.items()
        )
        print(output, end="")
        if args.output:
            with args.output.open("a", encoding="utf-8") as stream:
                stream.write(output)
        return
    entries = changed_entries(args.base, args.head)
    paths = [path for _, path in entries]
    live_paths = [path for status, path in entries if status != "D"]
    # Ready routing may execute from a different tree than the PR head. Check
    # the head's declarations as data, without importing its test modules.
    registry = (
        git_ci_policy_tests(args.head, live_paths) if args.ready else ci_policy_tests()
    )
    if problems := violations(live_paths, registry):
        parser.exit(1, "\n".join(problems) + "\n")
    removed_ci_tests = removed_ci_policy_tests(args.base, args.head, entries)
    selected = routes(paths, removed_ci_tests=removed_ci_tests)
    affected_tests = select_tests(paths, removed_ci_tests=removed_ci_tests)
    macos_required = macos_test_required(
        paths,
        affected_tests,
        diff_relevant=macos_diff_relevant(args.base, args.head, repository=Path.cwd()),
    )
    tests = affected_tests
    moves = None if args.queue else select_moves(args.base, args.head)
    if moves is not None:
        # Pure-move selection replaces affected tests while cli=true suppresses
        # docs_tests, so keep repository-wide guards explicitly (#2425).
        tests = sorted({*moves.tests, *repository_guard_targets(paths)})
    if args.ready:
        tests = ready_test_selection(paths, tests, removed_ci_tests=removed_ci_tests)
    if args.print_tests:
        print(tests if isinstance(tests, str) else json.dumps(tests))
        return
    ci_tests = ci_test_targets(paths, removed_ci_tests=removed_ci_tests)
    output = "".join(f"{key}={str(value).lower()}\n" for key, value in selected.items())
    output += f"setup_checks={str(setup_checks(paths)).lower()}\n"
    package_smoke = package_smoke_required(paths)
    output += f"package_smoke={str(package_smoke).lower()}\n"
    output += "move_modules=" + json.dumps(moves.modules if moves else []) + "\n"
    optional = []
    if not args.queue:
        optional = (
            ready_optional_tests(
                paths, affected_tests, removed_ci_tests=removed_ci_tests
            )
            if args.ready
            else routed_suites(paths, affected_tests)
        )
    output += f"optional_tests={json.dumps(optional)}\n"
    output += (
        "docs_tests="
        + json.dumps(
            [
                target
                for target in (
                    documentation_targets(paths, tests) if not selected["cli"] else []
                )
                if target.split("::")[0] not in ci_tests
            ]
        )
        + "\n"
        + f"site_validation={str(site_validation(paths) and not selected['site']).lower()}\n"
    )
    output += "tests=" + (tests if isinstance(tests, str) else json.dumps(tests)) + "\n"
    lanes = os_selection(
        paths,
        tests,
        cli=selected["cli"],
        arm64_required=(affected_tests == "all" or moves is not None),
        macos_required=macos_required,
    )
    runners = (
        queue_runners(
            paths, lanes, cli=selected["cli"], removed_ci_tests=removed_ci_tests
        )
        if args.queue
        else []
    )
    output += f"queue_runners={json.dumps(runners)}\n"
    queue_tests = queue_test_targets(paths) if runners else []
    output += f"queue_tests={json.dumps(queue_tests)}\n"
    coverage = required_layers(lanes, optional_tools=bool(optional))
    certified = set(args.certified) if args.ready and moves is None else set()
    output += f"test_certified={str(coverage <= certified).lower()}\n"
    output += f"required_layers={json.dumps(sorted(coverage))}\n"
    for os, targets in lanes.items():
        if moves is not None and targets == [] and os != "macos":
            # Import/collection validation still needs a runner when no test imports it.
            targets = list(SMOKE_TESTS)
        if args.queue:
            targets = []
        output += (
            f"{os}_tests="
            + (targets if isinstance(targets, str) else json.dumps(targets))
            + "\n"
        )
        output += f"{os}_smoke={str(not selected['cli'] and bool(targets)).lower()}\n"
    ci = bool(ci_tests) or any(ci_path(path, removed_ci_tests) for path in paths)
    output += f"ci={str(ci).lower()}\n"
    output += "ci_tests=" + json.dumps(ci_tests) + "\n"
    output += (
        "python_files="
        + json.dumps(
            [path for path in paths if path.endswith(".py") and Path(path).is_file()]
        )
        + "\n"
    )
    output += "routed=true\n"
    print(output, end="")
    if args.output:
        with args.output.open("a", encoding="utf-8") as stream:
            stream.write(output)
    if args.summary:
        elapsed = time.perf_counter() - started
        with args.summary.open("a", encoding="utf-8") as stream:
            stream.write(
                f"\nRoute time: {elapsed:.2f}s (paths={len(paths)}, scan_cache={'on' if args.scan_cache else 'off'})\n"
            )


if __name__ == "__main__":
    main()
