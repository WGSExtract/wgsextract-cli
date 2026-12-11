"""Focused workflow paths regressions."""

from pathlib import Path

import pytest

from scripts.ci_changes import routes
from scripts.ci_test_dependencies import docs_test_targets, repository_guard_targets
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
    "code", ["src/wgsextract_cli/main.py", ".github/workflows/pr_ci.yml", "pixi.toml"]
)
def test_docs_fast_path_909_does_not_hide_mixed_code_pushes(code: str) -> None:
    triggered = triggered_workflows(["README.md", code])
    assert triggered == EVERY_MAIN_PUSH | {"codeql.yml", "pages.yml"}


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


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/api/_params.py",
        "src/wgsextract_cli/commands/registry.py",
        "src/wgsextract_cli/core/settings_schema.py",
        "docs/data/configuration-guide.md",
    ],
)
def test_1531_generated_reference_inputs_trigger_pages_deployment(path: str) -> None:
    assert "pages.yml" in triggered_workflows([path])


def test_1778_mockup_git_helper_edits_trigger_pages_deployment() -> None:
    assert "pages.yml" in triggered_workflows(["scripts/maintainer_git.py"])


def test_1781_shared_site_validator_changes_trigger_pages() -> None:
    assert "pages.yml" in triggered_workflows(["scripts/site_source_validation.py"])


def test_docs_screenshot_capture_changes_trigger_pages() -> None:
    assert "pages.yml" in triggered_workflows(
        ["gui/app/scripts/capture-docs-screenshot.mjs"]
    )


def test_site_release_updater_changes_trigger_pages() -> None:
    assert "pages.yml" in triggered_workflows(["scripts/update_site_release.py"])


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
        "src/wgsextract_cli/server/http_api.py",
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
