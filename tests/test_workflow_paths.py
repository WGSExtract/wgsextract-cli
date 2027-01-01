"""Focused workflow paths regressions."""

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_capacity_macos, ci_preflight
from scripts.ci_changes import (
    SITE_PREFIXES,
    changed_entries,
    gui_ci_routes,
    routes,
    windows_arm64_routes,
)
from scripts.ci_test_dependencies import docs_test_targets, repository_guard_targets
from scripts.pr_checks_ready import checks_ready
from tests.test_ci_preflight import selection
from tests.test_github_actions_policy import (
    event_path_filters as event_path_filters,
)
from tests.test_github_actions_policy import (
    github_glob_matches as github_glob_matches,
)
from tests.test_github_actions_policy import (
    github_paths_select as github_paths_select,
)
from tests.test_github_actions_policy import (
    triggered_workflows as triggered_workflows,
)

CI_POLICY = True


@pytest.mark.parametrize("action", ["synchronize", "ready_for_review"])
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/wgsextract_cli/core/microarray/__init__.py", True),
        ("src/wgsextract_cli/core/microarray/coordinates.py", True),
        ("src/wgsextract_cli/core/microarray/chm13_calls.py", True),
        ("src/wgsextract_cli/core/microarray/identity.py", True),
        ("src/wgsextract_cli/core/microarray/nested/probes.py", True),
        ("src/wgsextract_cli/core/microarray_targets.py", True),
        ("src/wgsextract_cli/core/microarray/README.md", False),
    ],
)
def test_826_package_moves_preserve_real_chip_concordance_trigger(
    path: str, expected: bool, action: str
) -> None:
    selected = triggered_workflows([path], "pull_request", action=action)
    assert ("remote_resources.yml" in selected) is expected


def test_native_path_manifest_changes_trigger_windows_tools() -> None:
    selected = triggered_workflows(
        ["src/wgsextract_cli/core/windows_native_paths.py"], "pull_request"
    )
    assert "windows_tools.yml" in selected


def test_1718_benchmark_catalog_move_keeps_url_audit() -> None:
    selected = triggered_workflows(
        ["src/wgsextract_cli/core/benchmark_models.py"], "pull_request"
    )
    assert "remote_resources.yml" in selected


def test_910_docs_readiness_preserves_path_filters_and_runner_free_cancellation() -> (
    None
):
    assert triggered_workflows(["README.md"], "pull_request") == {"pr_ci.yml"}
    assert triggered_workflows(
        ["README.md"], "pull_request", action="ready_for_review"
    ) == {"pr_ci.yml"}


# Any main push, prose included, can make an auto-merging PR conflict (#1281);
# the watcher is one five-minute API-only job.
EVERY_MAIN_PUSH = {"gitleaks.yml", "auto_merge_watch.yml"}


@pytest.mark.parametrize(
    "paths",
    [
        [".github/copilot-instructions.md", "gui/AGENTS.md"],
        ["native/deepvariant/README.md", "gui/app/README.md", "packaging/README.md"],
    ],
)
def test_docs_fast_path_909_does_not_start_heavy_push_ci(paths: list[str]) -> None:
    triggered = triggered_workflows(paths)
    assert triggered == EVERY_MAIN_PUSH


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["docs/developer_setup.md", "native/README.md"],
        ["docs/nested/new-prose.md"],
        ["gui/docs/settings.md"],
        ["gui/devdocs/architecture.md"],
        ["site_src/new-guide.md"],
    ],
)
def test_docs_fast_path_909_keeps_pages_for_handwritten_site_prose(
    paths: list[str],
) -> None:
    triggered = triggered_workflows(paths)
    assert triggered == EVERY_MAIN_PUSH | {"pages.yml"}


@pytest.mark.parametrize(
    "reference",
    [
        "site_src/api.md",
        "site_src/commands.md",
        "site_src/cli.md",
        "site_src/index.md",
        "site_src/install.md",
        "gui/site_src/index.md",
        "gui/devdocs/distribution.md",
        "gui/docs/CHANGELOG.md",
    ],
)
def test_docs_fast_path_909_generated_markdown_never_starts_heavy_suites(
    reference: str,
) -> None:
    triggered = triggered_workflows([reference])
    assert EVERY_MAIN_PUSH <= triggered <= EVERY_MAIN_PUSH | {"pages.yml"}
    assert triggered_workflows([reference], "pull_request") == {"pr_ci.yml"}
    assert not routes([reference])["cli"]


@pytest.mark.parametrize(
    ("code", "warmers"),
    [
        ("src/wgsextract_cli/main.py", set()),
        (".github/workflows/pr_ci.yml", set()),
        ("pixi.toml", {"warm_daemon_cache.yml"}),
    ],
)
def test_docs_fast_path_909_does_not_hide_mixed_code_pushes(
    code: str, warmers: set[str]
) -> None:
    triggered = triggered_workflows(["README.md", code])
    assert triggered == EVERY_MAIN_PUSH | {"codeql.yml", "pages.yml"} | warmers


def test_github_path_filters_reinclude_only_matching_files_in_order() -> None:
    patterns = ["**", "!**/*.md", "docs/api.md", "!docs/private/**"]
    assert github_paths_select(["docs/api.md"], patterns)
    assert not github_paths_select(["README.md", ".github/policy.md"], patterns)
    assert not github_paths_select(["docs/private/script.py"], patterns)
    assert github_paths_select(["README.md", "scripts/check.py"], patterns)
    assert not github_glob_matches("docs/nested/api.md", "docs/*.md")


def test_filter_reader_keeps_push_and_pr_paths_separate(tmp_path: Path) -> None:
    workflow = tmp_path / "filters.yml"
    workflow.write_text(
        "name: filters\non:\n"
        "  push:\n"
        "    branches: [main] # main only\n"
        "    paths:\n"
        '      - "**"\n'
        '      - "!**/*.md"\n'
        '      - "docs/api.md"\n'
        "  pull_request:\n"
        "    types: [opened, synchronize, ready_for_review]\n"
        "    paths-ignore:\n"
        '      - "**/*.md"\n'
        "jobs:\n  test:\n    paths: [unrelated]\n",
        encoding="utf-8",
    )
    push = event_path_filters(workflow, "push")
    pr = event_path_filters(workflow, "pull_request")
    assert push is not None and pr is not None
    assert github_paths_select(["docs/api.md"], push["paths"])
    assert not github_paths_select(["README.md"], push["paths"])
    assert any(github_glob_matches("docs/api.md", path) for path in pr["paths-ignore"])
    assert event_path_filters(workflow, "merge_group") is None


@pytest.mark.parametrize(
    "events",
    [
        "on: {push: {paths: ['**', '!**/*.md']}, pull_request: null}\n",
        "on:\n    push: {paths: ['**', '!**/*.md']}\n",
        "on:\n    push:\n        paths:\n            - '**'\n            - '!**/*.md'\n",
        "on:\n    push:\n        paths:\n        - '**'\n        - '!**/*.md'\n",
    ],
)
def test_review_911_filter_reader_accepts_flow_and_relative_indentation(
    tmp_path: Path, events: str
) -> None:
    workflow = tmp_path / "flow.yml"
    workflow.write_text(
        f"name: formatting regression\n{events}jobs: {{}}\n", encoding="utf-8"
    )
    push = event_path_filters(workflow, "push")
    assert push is not None
    assert not github_paths_select(["docs/api.md"], push["paths"])
    assert github_paths_select(["src/main.py"], push["paths"])


@pytest.mark.parametrize("events", ["on: push\n", "on: [push, workflow_dispatch]\n"])
def test_review_911_inline_events_keep_unfiltered_pushes(
    tmp_path: Path, events: str
) -> None:
    workflow = tmp_path / "inline.yml"
    workflow.write_text(events, encoding="utf-8")
    assert event_path_filters(workflow, "push") == {}
    assert event_path_filters(workflow, "pull_request") is None


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md", "docs/developer_setup.md"],
        ["native/README.md", "packaging/windows/new-guide.md"],
        ["gui/app/README.md", "gui/tools/packaging/README.md"],
        [".github/actions/setup-gui/README.md", ".github/workflows/new-guide.md"],
        ["site_src/new-guide.md", "gui/site_src/new-guide.md"],
    ],
)
def test_docs_fast_path_909_pr_prose_runs_only_area_checks(paths: list[str]) -> None:
    assert triggered_workflows(paths, "pull_request") == {"pr_ci.yml"}
    selected = routes(paths)
    # Prose runs only the repository-wide scans (#2425) in the docs lane.
    assert selected["docs"]
    assert docs_test_targets(paths) == repository_guard_targets(paths)
    assert not any(selected[area] for area in ("cli", "native"))


@pytest.mark.parametrize(
    "reference", ["site_src/api.md", "site_src/commands.md", "site_src/cli.md"]
)
def test_docs_fast_path_909_pr_generated_docs_keep_freshness_checks(
    reference: str,
) -> None:
    assert "pr_ci.yml" in triggered_workflows([reference], "pull_request")
    assert routes([reference])["docs"]


def test_1531_generated_inputs_and_helpers_trigger_pages_deployment() -> None:
    paths = (
        # Generated reference inputs (#1531)
        "src/wgsextract_cli/api/_params.py",
        "src/wgsextract_cli/commands/registry.py",
        "src/wgsextract_cli/core/settings_schema.py",
        "docs/data/configuration-guide.md",
        # Mockup git helper (#1778), shared site validator (#1781), screenshot & release helpers
        "scripts/maintainer_git.py",
        "scripts/site_source_validation.py",
        "scripts/site_links.py",
        "gui/next/scripts/build-learn-site.mjs",
        "gui/next/src/routes/learn/Glossary.svelte",
        "gui/next/src/locale.ts",
        "gui/next/src/tasks/routes.ts",
        "gui/next/src/json.ts",
        "gui/resources/BuiltinStrings/strings.en.toml",
        "site_src/get.html",
        "gui/app/scripts/capture-docs-screenshot.mjs",
        "scripts/update_site_release.py",
    )
    for path in paths:
        assert "pages.yml" in triggered_workflows([path]), path


def test_2871_learn_modules_trigger_both_site_builds(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    next_ui = root / "gui/next"
    if not shutil.which("node") or not (next_ui / "node_modules/vite").is_dir():
        pytest.skip("Learn build needs Node and npm ci in gui/next")
    output = tmp_path / "learn.json"
    subprocess.run(
        [
            "node",
            "scripts/build-learn-site.mjs",
            str(output),
            "--client-dir",
            str(tmp_path),
        ],
        cwd=next_ui,
        check=True,
    )
    modules = set(json.loads(output.read_text(encoding="utf-8"))["modules"])
    # The inventory must include both Vite builds and imports outside gui/next.
    assert {
        "gui/next/src/routes/learn/site-render.ts",
        "gui/next/src/routes/learn/site-client.ts",
        "gui/app/shared/policy.ts",
    } <= modules
    filters = event_path_filters(root / ".github/workflows/pages.yml", "push")
    assert filters is not None
    assert not {
        path for path in modules if not github_paths_select([path], filters["paths"])
    }
    assert not {path for path in modules if not path.startswith(SITE_PREFIXES)}


def test_docs_fast_path_909_pr_code_still_runs_external_workflows() -> None:
    assert {
        "codeql.yml",
        "gui-ci.yml",
        "gui-dev-setup.yml",
    } <= triggered_workflows(
        ["README.md", "gui/app/web/packagers/tauri/src/main.rs"], "pull_request"
    )


@pytest.mark.parametrize(
    "path",
    [
        "scripts/gen_server_openapi.py",
        "src/wgsextract_cli/server/openapi.py",
        "src/wgsextract_cli/server/transport.py",
    ],
)
def test_1537_server_transport_inputs_trigger_gui_type_build(path: str) -> None:
    assert "gui-ci.yml" in triggered_workflows([path], "pull_request")


def test_builtin_strings_merge_driver_changes_trigger_gui_ci() -> None:
    assert "gui-ci.yml" in triggered_workflows(
        ["scripts/merge_builtin_strings.py"], "pull_request", action="ready_for_review"
    )


@pytest.mark.parametrize(
    ("path", "native"),
    [
        ("gui/app/web/packagers/tauri/src/native_picker.rs", True),
        ("gui/app/web/packagers/tauri/Cargo.lock", True),
        ("gui/tools/tasks.py", True),
        ("gui/app/tests/alignment-state.test.mjs", False),
        ("gui/scripts/build_site.py", False),
    ],
)
def test_1706_gui_checks_route_rust_and_python_changes(path: str, native: bool) -> None:
    workflows = triggered_workflows([path], "pull_request", action="ready_for_review")
    assert "gui-ci.yml" in workflows
    assert ("gui-rust.yml" in workflows) is native


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("gui/scripts/dev_setup.sh", True),
        ("gui/scripts/dev_setup.ps1", True),
        ("gui/scripts/dev_setup.py", True),
        ("gui/scripts/smoke-dev.py", True),
        ("gui/Makefile", True),
        ("gui/make.ps1", True),
        ("gui/pyproject.toml", True),
        ("gui/uv.lock", True),
        ("gui/app/package-lock.json", True),
        ("gui/app/tsconfig.json", True),
        ("gui/next/package-lock.json", True),
        ("gui/next/vite.config.js", True),
        ("gui/next/scripts/dev.mjs", True),
        ("gui/next/scripts/locale-catalogues.mjs", True),
        ("gui/app/scripts/build-policy-bundle.mjs", True),
        ("gui/app/scripts/build-server-contracts.mjs", True),
        ("gui/app/scripts/build-web-assets.mjs", True),
        ("gui/app/scripts/build-wgse-icons.mjs", True),
        ("gui/app/scripts/run-daemon.mjs", True),
        ("gui/app/scripts/run-tauri.mjs", True),
        ("gui/app/web/packagers/tauri/src/main.rs", True),
        ("gui/examples/WGSExtract/manifest.json", True),
        ("scripts/gen_server_openapi.py", True),
        ("daemon/go.mod", True),
        (".github/workflows/gui-dev-setup.yml", True),
        (".github/actions/setup-gui/action.yml", True),
        (".github/actions/rust-cache/action.yml", True),
        ("gui/next/src/routes/library/model.ts", False),
        ("gui/app/web/src/server/action-runner.ts", False),
        ("gui/app/tests/conformance.test.mjs", False),
        ("gui/examples/WGSExtract/pages/library.json", False),
    ],
)
def test_2292_gui_dev_setup_triggers_only_on_bootstrap_and_tauri_inputs(
    path: str, expected: bool
) -> None:
    selected = triggered_workflows([path], "pull_request", action="ready_for_review")
    assert ("gui-dev-setup.yml" in selected) is expected


@pytest.mark.parametrize("action", ["synchronize", "ready_for_review"])
@pytest.mark.parametrize("locale", ["en", "de"])
def test_2292_gui_catalogue_changes_keep_pr_checks_without_bootstrap(
    locale: str, action: str
) -> None:
    paths = [f"gui/resources/BuiltinStrings/strings.{locale}.toml"]
    selected = triggered_workflows(paths, "pull_request", action=action)
    assert {"gui-ci.yml", "pr_ci.yml"} <= selected
    assert gui_ci_routes(paths)["next_browser"]
    assert "gui-dev-setup.yml" not in selected


def test_2292_gui_catalogue_change_does_not_hide_bootstrap_inputs() -> None:
    paths = [
        "gui/resources/BuiltinStrings/strings.en.toml",
        "gui/next/scripts/locale-catalogues.mjs",
    ]
    selected = triggered_workflows(paths, "pull_request", action="ready_for_review")
    assert {"gui-ci.yml", "gui-dev-setup.yml"} <= selected


def test_2292_policy_change_triggers_gui_ci_and_next_browser() -> None:
    paths = ["policy/defaults/clinical.json"]
    selected = triggered_workflows(paths, "pull_request", action="ready_for_review")
    assert "gui-ci.yml" in selected
    assert gui_ci_routes(paths) == {
        "workflows": False,
        "next_browser": True,
        "next_browser_daemon_only": False,
        "read_set_only": False,
    }


def test_2292_ancestry_regions_change_triggers_gui_ci_and_next_browser() -> None:
    paths = ["scripts/ancestry_reference/regions.py"]
    selected = triggered_workflows(paths, "pull_request", action="ready_for_review")
    assert "gui-ci.yml" in selected
    assert gui_ci_routes(paths) == {
        "workflows": False,
        "next_browser": True,
        "next_browser_daemon_only": False,
        "read_set_only": False,
    }


def test_2292_gui_ci_gates_workflows_and_next_browser_via_changes_job() -> None:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/gui-ci.yml"
    ).read_text(encoding="utf-8")
    assert "scripts/ci_changes.py --gui --base HEAD^1 --head HEAD" in workflow
    assert "needs.changes.outputs.workflows == 'true'" in workflow
    assert "needs.changes.outputs.next_browser == 'true'" in workflow
    assert "needs.changes.outputs.next_browser_daemon_only == 'true'" in workflow


def test_2292_only_web_path_picker_browser_test_uses_wgsextractd() -> None:
    """Guard gui-ci.yml's daemon-only fast path against new live-daemon browser tests."""
    next_tests = Path(__file__).resolve().parents[1] / "gui/next/tests"
    daemon_browser_tests = sorted(
        path.name
        for path in next_tests.glob("*.browser.mjs")
        if any(
            token in path.read_text(encoding="utf-8")
            for token in (
                "wgsextractd",
                "startWgsextractd",
                "production-picker-build",
            )
        )
    )
    assert daemon_browser_tests == ["web-path-picker.browser.mjs"]


def test_2292_windows_arm64_gates_package_builds_via_changes_job() -> None:
    root = Path(__file__).resolve().parents[1]
    workflow_path = root / ".github/workflows/windows_arm64.yml"
    workflow = workflow_path.read_text(encoding="utf-8")
    assert "scripts/ci_changes.py --windows-arm64 --base HEAD^1 --head HEAD" in workflow
    assert "needs.changes.outputs.build_packages == 'true'" in workflow
    # The shared pytest files run once per workflow run, never once per recipe.
    tests_job = workflow.split("\n  native-tests:\n", 1)[1].split("\n  qualify:\n", 1)[
        0
    ]
    qualify_job = workflow.split("\n  qualify:\n", 1)[1].split("\n  pipeline:\n", 1)[0]
    assert "build_packages" not in tests_job
    assert "needs:" not in tests_job
    assert "pytest" not in qualify_job
    for test in (
        "tests/test_windows_arm64.py",
        "tests/test_dependency_probes.py",
        *(
            f"packaging/windows-arm64/tests/{path.name}"
            for path in (root / "packaging/windows-arm64/tests").glob("test_*.py")
        ),
    ):
        assert test in tests_job, test
    # Every PR path pattern in windows_arm64.yml other than the two test-only
    # files must route to full package rebuilds (including windows_arm64.py,
    # copied into FastQC, and restore_pixi_hashes.py, run by install_candidate).
    test_only = {
        "tests/test_windows_arm64.py",
        "tests/test_pixi_hash_restore.py",
    }
    pr_filters = event_path_filters(workflow_path, "pull_request")
    assert pr_filters is not None
    for pattern in pr_filters["paths"]:
        if pattern.startswith("!"):
            continue
        sample = pattern.replace("/**", "/sample.txt")
        expected = sample not in test_only
        assert windows_arm64_routes([sample])["build_packages"] is expected, pattern


def test_2292_glimpse2_skips_test_imputation_pr_rebuilds_and_keeps_k_selectors_valid() -> (
    None
):
    root = Path(__file__).resolve().parents[1]
    assert "glimpse2.yml" not in triggered_workflows(
        ["tests/test_imputation.py"], "pull_request", action="ready_for_review"
    )
    assert "glimpse2.yml" in triggered_workflows(
        ["tests/fixtures/imputation_hg002/ref.fa"],
        "pull_request",
        action="ready_for_review",
    )
    assert "glimpse2.yml" in triggered_workflows(
        ["packaging/glimpse2/recipe.yaml"], "pull_request", action="ready_for_review"
    )
    glimpse_yml = (root / ".github/workflows/glimpse2.yml").read_text(encoding="utf-8")
    imputation_tree = ast.parse(
        (root / "tests/test_imputation.py").read_text(encoding="utf-8")
    )
    defined_tests = {
        node.name
        for node in ast.walk(imputation_tree)
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }
    selectors = re.findall(r'-k\s+"?([^"\n]+)"?', glimpse_yml)
    assert selectors
    for expr in selectors:
        tokens = [
            tok.strip() for tok in re.split(r"\s+(?:or|and)\s+", expr) if tok.strip()
        ]
        for token in tokens:
            assert any(token in name for name in defined_tests), (
                f"glimpse2.yml -k token {token!r} matches no test in tests/test_imputation.py"
            )


def test_arm64_pytest_job_installs_native_go_before_using_fake_tools() -> None:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/windows_arm64.yml"
    ).read_text(encoding="utf-8")
    job = workflow.split("\n  native-tests:\n", 1)[1].split("python -m pytest", 1)[0]
    setup = job.split("uses: ./.github/actions/setup-gui", 1)[1].split("\n      -", 1)[
        0
    ]
    assert 'go: "true"' in setup
    assert "npm-install: none" in setup


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = "tests/fixtures/read_set/names.json"


@pytest.mark.parametrize(
    "name", ["names", "name_sets", "resolution", "ranking", "diagnostics"]
)
@pytest.mark.parametrize("action", ["synchronize", "ready_for_review"])
def test_3271_read_set_fixture_triggers_gui_consumers(name: str, action: str) -> None:
    selected = triggered_workflows(
        [f"tests/fixtures/read_set/{name}.json"], "pull_request", action=action
    )
    assert "gui-ci.yml" in selected
    assert not {"gui-dev-setup.yml", "gui-rust.yml"} & selected


@pytest.mark.parametrize(
    ("paths", "fixture_only"),
    [
        ([FIXTURE], True),
        ([FIXTURE, "tests/fixtures/read_set/name_sets.json"], True),
        (["tests/fixtures/read_set/future.json"], True),
        ([], False),
        (["tests/fixtures/read_set_other/names.json"], False),
        (["tests/fixtures/unrelated.json"], False),
        ([FIXTURE, "gui/next/src/read-set-change.ts"], False),
        ([FIXTURE, "daemon/read-set-change.go"], False),
        ([FIXTURE, "unknown/input.txt"], False),
        ([FIXTURE, "README.md"], False),
    ],
)
def test_3271_read_set_only_route_preserves_mixed_diffs(
    paths: list[str], fixture_only: bool
) -> None:
    selected = gui_ci_routes(paths)
    assert selected["read_set_only"] is fixture_only
    if fixture_only:
        assert not selected["next_browser"]
        assert not selected["next_browser_daemon_only"]
        assert not selected["workflows"]
    else:
        without_fixtures = [
            p for p in paths if not p.startswith("tests/fixtures/read_set/")
        ]
        for route in ("workflows", "next_browser", "next_browser_daemon_only"):
            assert selected[route] == gui_ci_routes(without_fixtures)[route]


@pytest.mark.parametrize(
    "companions",
    [
        ["src/wgsextract_cli/core/read_set.py", "tests/test_read_set.py"],
        ["docs/release-notes/unreleased/3271-read-set.md"],
    ],
)
def test_3271_mixed_read_set_contract_changes_add_platforms_not_next_browsers(
    companions: list[str],
) -> None:
    assert "gui-ci.yml" not in triggered_workflows(companions, "pull_request")
    paths = [FIXTURE, *companions]
    assert "gui-ci.yml" in triggered_workflows(paths, "pull_request")
    selected = gui_ci_routes(paths)
    assert not selected["read_set_only"]
    assert not selected["next_browser"]
    assert not selected["next_browser_daemon_only"]


def test_3271_unrelated_fixture_does_not_trigger_gui() -> None:
    assert "gui-ci.yml" not in triggered_workflows(
        ["tests/fixtures/unrelated.json"], "pull_request"
    )


@pytest.mark.parametrize("mixed", [False, True])
def test_3271_read_set_capacity_matches_hosted_route(
    monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    paths = [FIXTURE]
    if mixed:
        paths.append("gui/next/src/read-set-change.ts")
    monkeypatch.setattr(ci_capacity_macos, "select_tests", lambda _: [])
    monkeypatch.setattr(ci_capacity_macos, "ready_test_selection", lambda *_: [])
    monkeypatch.setattr(
        ci_capacity_macos, "macos_test_required", lambda *_, **__: False
    )
    monkeypatch.setattr(
        ci_capacity_macos, "os_selection", lambda *_, **__: {"macos": []}
    )
    result = ci_capacity_macos.forecast(
        "owner/repo",
        {"base": {"sha": "base", "ref": "main"}, "head": {"sha": "head"}},
        lambda _: {
            "files": [{"filename": p, "status": "modified", "patch": ""} for p in paths]
        },
        check_certificate=False,
    )
    assert result.get("gui-ci.yml", 0) == int(mixed)


def test_3271_read_set_workflow_runs_consumers_without_platform_jobs() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/gui-ci.yml").read_text(encoding="utf-8")
    )
    jobs = workflow["jobs"]
    consumer = jobs["read-set"]
    assert consumer["runs-on"] == "ubuntu-latest"
    assert consumer["needs"] == "changes"
    assert "needs.changes.outputs.read_set_only == 'true'" in consumer["if"]
    commands = "\n".join(step.get("run", "") for step in consumer["steps"])
    assert "go test -trimpath -count=1 ./internal/library" in commands
    assert "tests/read-pairs.test.ts tests/library-metadata.test.ts" in commands
    assert "npm ci --ignore-scripts" in commands
    for job in ("mac-cert", "checks", "test"):
        assert "needs.changes.outputs.read_set_only != 'true'" in jobs[job]["if"]
        assert "changes" in jobs[job]["needs"]
    assert "read_set_only=false" in jobs["changes"]["steps"][-1]["run"]
    assert workflow["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("bucket", ["fail", "pending", "pass"])
def test_3271_read_set_consumer_failure_blocks_readiness(bucket: str) -> None:
    checks: list[dict[str, Any]] = [
        {
            "name": name,
            "workflow": "PR area checks",
            "bucket": "pass",
            "link": f"https://github.com/o/r/actions/runs/1/job/{i}",
        }
        for i, name in enumerate(("changes", "required"))
    ]
    checks.append(
        {
            "name": "GUI read-set fixture consumers (Linux)",
            "workflow": "GUI CI",
            "bucket": bucket,
        }
    )
    assert checks_ready(checks, run_id=1) is (bucket == "pass")


@pytest.mark.parametrize("into_fixtures", [False, True])
def test_3271_read_set_rename_keeps_both_sides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, into_fixtures: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    source, destination = FIXTURE, "gui/next/renamed.json"
    if into_fixtures:
        source, destination = destination, source
    Path(source).parent.mkdir(parents=True)
    Path(source).write_text("[]", encoding="utf-8")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    Path(destination).parent.mkdir(parents=True, exist_ok=True)
    Path(source).rename(destination)
    subprocess.run(["git", "add", "-A"], check=True)
    entries = changed_entries("HEAD", "--cached", two_dot=True)
    assert set(entries) == {("D", source), ("A", destination)}
    selected = gui_ci_routes([path for _, path in entries])
    assert not selected["read_set_only"]
    assert selected["next_browser"]


@pytest.mark.parametrize("diff", [None, {"files": [{"filename": FIXTURE}] * 300}])
def test_3271_read_set_unknown_or_truncated_forecast_keeps_mac_demand(
    diff: Any,
) -> None:
    result = ci_capacity_macos.forecast(
        "owner/repo",
        {"base": {"sha": "base", "ref": "main"}, "head": {"sha": "head"}},
        lambda _: diff,
        check_certificate=False,
    )
    assert result["gui-ci.yml"] == 1


@pytest.mark.parametrize("fixture_only", [True, False])
def test_3271_read_set_preflight_adds_go_execution_without_dropping_checks(
    fixture_only: bool,
) -> None:
    paths = ["/".join(("tests", "fixtures", "read_set", "names.json"))]
    if not fixture_only:
        paths.append("/".join(("gui", "next", "src", "App.svelte")))
    steps = ci_preflight.gui_steps(selection(*paths, targets=[]))
    names = [step.name for step in steps]
    assert {"tool-schema", "daemon-compile", "app-lint", "app-test"} <= set(names)
    assert ("read-set-go" in names) is fixture_only
    if fixture_only:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/gui-ci.yml").read_text(encoding="utf-8")
        )
        hosted = next(
            step
            for step in workflow["jobs"]["read-set"]["steps"]
            if step.get("working-directory") == "daemon"
        )
        planned = next(step for step in steps if step.name == "read-set-go")
        # contract: preflight must execute, not merely compile, the hosted Go consumer.
        assert planned.command == shlex.split(hosted["run"])
        assert planned.cwd == "daemon"
        assert planned.env == hosted["env"]
        hosted_node = next(
            shlex.split(step["run"])
            for step in workflow["jobs"]["read-set"]["steps"]
            if step.get("run", "").startswith("node ")
        )
        runtime = json.loads(
            (ROOT / "gui" / "app" / "scripts" / "node-test-runtime.json").read_text(
                encoding="utf-8"
            )
        )["nextUnitArgs"]
        # Both runners must load TypeScript and catalogues with the same options.
        assert hosted_node[1 : 1 + len(runtime)] == runtime


@pytest.mark.skipif(not shutil.which("go"), reason="requires Go")
def test_3271_read_set_go_failure_propagates_from_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "daemon" / "internal" / "library"
    package.mkdir(parents=True)
    (tmp_path / "daemon" / "go.mod").write_text(
        "module example.com/daemon\n\ngo 1.22\n", encoding="utf-8"
    )
    (package / "read_set_test.go").write_text(
        'package library\nimport "testing"\n'
        'func TestReadSet(t *testing.T) { t.Fatal("read-set consumer failed") }\n',
        encoding="utf-8",
    )
    fixture = "/".join(("tests", "fixtures", "read_set", "names.json"))
    steps = ci_preflight.gui_steps(selection(fixture, targets=[]))
    monkeypatch.chdir(tmp_path)
    outcomes = ci_preflight.run_plan(
        [step for step in steps if step.cwd == "daemon"], tmp_path, None
    )
    assert [(outcome.step.name, outcome.status) for outcome in outcomes] == [
        ("daemon-compile", "passed"),
        ("read-set-go", "failed"),
    ]


@pytest.fixture
def read_set_node_bin() -> Path:
    node = shutil.which("node", path=ci_preflight.host_path())
    if node is None or not shutil.which("npm", path=ci_preflight.host_path()):
        pytest.skip("requires host Node and npm")
    # Probe the needed flag, not just Node's major version: early Node 22 lacks it.
    # Resolve version-manager shims before moving outside the prepared checkout.
    probe = subprocess.run(
        [node, "--experimental-strip-types", "-p", "process.execPath"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if probe.returncode:
        pytest.skip("requires Node with --experimental-strip-types")
    return Path(probe.stdout.strip()).parent


@pytest.mark.parametrize("supported", [False, True])
def test_3271_read_set_node_probe_requires_strip_types(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    supported: bool,
) -> None:
    executable = tmp_path / "bin" / "node"
    monkeypatch.setattr(shutil, "which", lambda *_, **__: str(executable))

    def probe(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--experimental-strip-types" in command
        return subprocess.CompletedProcess(
            command, 0 if supported else 9, stdout=f"{executable}\n"
        )

    monkeypatch.setattr(subprocess, "run", probe)
    if supported:
        assert request.getfixturevalue("read_set_node_bin") == executable.parent
    else:
        with pytest.raises(pytest.skip.Exception, match="--experimental-strip-types"):
            request.getfixturevalue("read_set_node_bin")


@pytest.mark.parametrize(
    "failing_suite", ["read-pairs.test.ts", "library-metadata.test.ts"]
)
def test_3271_app_test_includes_read_set_suites_and_propagates_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_suite: str,
    read_set_node_bin: Path,
) -> None:
    # Exercise the real app -> npm -> Node runner chain without app dependencies.
    # Sentinels have the consumer filenames and fail in turn, so neither may be skipped.
    monkeypatch.setenv(
        "PATH", os.pathsep.join((str(read_set_node_bin), ci_preflight.host_path()))
    )
    gui = tmp_path / "gui"
    sources = (
        ("tools", "tasks.py"),
        ("tools", "precheck.py"),
        ("next", "scripts", "run-unit-tests.mjs"),
        ("app", "scripts", "node-test-runtime.json"),
        ("app", "scripts", "test-workers.mjs"),
    )
    for parts in sources:
        destination = gui.joinpath(*parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT.joinpath("gui", *parts), destination)
    manifest = json.loads(
        (ROOT / "gui" / "next" / "package.json").read_text(encoding="utf-8")
    )
    (gui / "next" / "package.json").write_text(
        json.dumps(
            {"type": "module", "scripts": {"test": manifest["scripts"]["test"]}}
        ),
        encoding="utf-8",
    )
    (gui / "next" / "package-lock.json").write_text(
        '{"packages": {"": {}}}', encoding="utf-8"
    )
    tests = gui / "next" / "tests"
    tests.mkdir()
    (tests / "use-catalogues.mjs").write_text("", encoding="utf-8")
    for name in ("read-pairs.test.ts", "library-metadata.test.ts"):
        body = 'throw new Error("consumer failed");' if name == failing_suite else ""
        (tests / name).write_text(
            'import test from "node:test";\n'
            f'const suite: string = "{name}";\n'
            'test(suite, () => { console.log("read-set consumer executed: " + suite); '
            f"{body} }});\n",
            encoding="utf-8",
        )
    fixture = "/".join(("tests", "fixtures", "read_set", "names.json"))
    app = next(
        step
        for step in ci_preflight.gui_steps(selection(fixture, targets=[]))
        if step.name == "app-test"
    )
    # Readiness is tested separately; this dependency-free checkout tests execution.
    app = replace(app, ready=None)
    monkeypatch.chdir(tmp_path)
    outcome = ci_preflight.run_step(app, tmp_path, None)
    assert outcome.status == "failed"
    assert outcome.log is not None
    output = outcome.log.read_text(encoding="utf-8")
    for name in ("read-pairs.test.ts", "library-metadata.test.ts"):
        assert f"read-set consumer executed: {name}" in output
    assert "consumer failed" in output
