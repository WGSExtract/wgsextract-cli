"""Regression coverage for area routing and small-PR landing."""

from __future__ import annotations

import ast
import fnmatch as fnmatch
import functools
import io
import json as json
import os as os
import re
import shutil
import subprocess as subprocess
import sys as sys
from contextlib import redirect_stdout
from pathlib import Path as Path
from pathlib import PurePosixPath as PurePosixPath
from typing import Any as Any

import pytest as pytest

from scripts import (
    ci_changes,
    ci_codeql_scope,
    ci_moves,
    ci_select_tests,
    ci_test_dependencies,
)
from scripts import pr_checks_ready as pr_checks_ready
from scripts.ci_certifications import required_layers
from scripts.ci_changes import gui_ci_routes, windows_arm64_routes
from scripts.ci_changes import queue_test_targets as queue_test_targets
from scripts.ci_changes import queue_windows_required as queue_windows_required
from scripts.ci_changes import routes as routes
from scripts.ci_changes import setup_checks as setup_checks
from scripts.ci_changes import site_validation as site_validation
from scripts.ci_codeql_scope import EXTENSIONS as EXTENSIONS
from scripts.ci_codeql_scope import LANGUAGES as LANGUAGES
from scripts.ci_optional_tools import routed_suites as routed_suites
from scripts.ci_select_tests import ci_path as ci_path
from scripts.ci_select_tests import ci_test_targets as ci_test_targets
from scripts.ci_select_tests import os_selection
from scripts.ci_select_tests import select_tests as select_tests
from scripts.ci_test_dependencies import DOCS_ONLY_SCRIPTS as DOCS_ONLY_SCRIPTS
from scripts.ci_test_dependencies import DOCS_TEST_TARGETS as DOCS_TEST_TARGETS
from scripts.ci_test_dependencies import (
    GENERATED_DOCS,
    ROOT,
    marked_test_modules,
    repository_guard_targets,
)
from scripts.ci_test_dependencies import docs_test_targets as docs_test_targets
from scripts.ci_test_dependencies import test_inputs as referenced_inputs
from scripts.ci_test_dependencies import test_module_paths as repository_test_modules
from scripts.pr_checks_ready import checks_ready as checks_ready
from scripts.pr_checks_ready import latest_ready_run as latest_ready_run
from tests.ci_routing_helpers import scans_repository, stage_router
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

_FAST_GIT_COMMIT = [
    "git",
    "-c",
    "user.name=CI",
    "-c",
    "user.email=ci@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "commit",
    "-qm",
]


def _ensure_git_template(
    cache_dir: Path,
    name: str,
    files: dict[str, str],
    *,
    allow_empty: bool = False,
) -> tuple[Path, str]:
    """Build a reusable git repository template once per pytest basetemp."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    template_dir = cache_dir / name
    marker = template_dir / "head.sha"
    repo_dir = template_dir / "checkout"
    if marker.is_file() and repo_dir.is_dir():
        return repo_dir, marker.read_text(encoding="utf-8").strip()
    with build_lock(str(template_dir) + ".lock"):
        if marker.is_file() and repo_dir.is_dir():
            return repo_dir, marker.read_text(encoding="utf-8").strip()
        staging = cache_dir / f"{name}.staging.{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staged_repo = staging / "checkout"
        staged_repo.mkdir(parents=True)
        try:
            subprocess.run(["git", "init", "-q"], cwd=staged_repo, check=True)
            subprocess.run(
                ["git", "config", "maintenance.auto", "false"],
                cwd=staged_repo,
                check=True,
            )
            subprocess.run(
                ["git", "config", "gc.auto", "0"],
                cwd=staged_repo,
                check=True,
            )
            for rel, content in files.items():
                target = staged_repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            if files:
                subprocess.run(["git", "add", "-A"], cwd=staged_repo, check=True)
            commit_cmd = [*_FAST_GIT_COMMIT, "base"]
            if allow_empty:
                commit_cmd.append("--allow-empty")
            subprocess.run(commit_cmd, cwd=staged_repo, check=True)
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=staged_repo,
                text=True,
                encoding="utf-8",
            ).strip()
            (staging / "head.sha").write_text(head, encoding="utf-8")
            if template_dir.exists():
                shutil.rmtree(template_dir)
            staging.rename(template_dir)
            return repo_dir, head
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def _env_without_pythonpath(**overrides: str) -> dict[str, str]:
    """Return a child environment stripped of ``PYTHONPATH`` for staged script runs."""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.update(overrides)
    return env


def _isolate_ci_caches(mp: pytest.MonkeyPatch) -> None:
    """Replace process-global CI scanner caches for the duration of ``mp``."""

    def _fresh_cache(fn: Any) -> Any:
        return functools.lru_cache(maxsize=None)(fn.__wrapped__)

    fresh_marked = _fresh_cache(ci_test_dependencies.marked_test_modules)
    fresh_inputs = _fresh_cache(ci_test_dependencies.test_inputs)
    fresh_graph = _fresh_cache(ci_select_tests.import_graph)
    fresh_ctx = _fresh_cache(ci_select_tests.selection_context)
    fresh_globs = _fresh_cache(ci_select_tests._glob_inputs)
    fresh_docs = _fresh_cache(ci_test_dependencies.present_docs_test_targets)

    mp.setattr(ci_test_dependencies, "marked_test_modules", fresh_marked)
    mp.setattr(ci_select_tests, "marked_test_modules", fresh_marked)
    mp.setattr(ci_test_dependencies, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "test_inputs", fresh_inputs)
    mp.setattr(ci_moves, "test_inputs", fresh_inputs)
    mp.setattr(ci_changes, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "import_graph", fresh_graph)
    mp.setattr(ci_moves, "import_graph", fresh_graph)
    mp.setattr(ci_select_tests, "selection_context", fresh_ctx)
    mp.setattr(ci_moves, "selection_context", fresh_ctx)
    mp.setattr(ci_select_tests, "_glob_inputs", fresh_globs)
    mp.setattr(ci_test_dependencies, "present_docs_test_targets", fresh_docs)
    mp.setattr(ci_changes, "_TEST_INPUT_INDEX", {})


def _run_ci_changes_in_process(cwd: Path, *args: str) -> str:
    """Run ``scripts.ci_changes.main`` in-process against real ``ROOT`` from ``cwd``."""
    argv = [str(ROOT / "scripts/ci_changes.py"), *args]
    stdout_buf = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(cwd)
        mp.setattr(sys, "argv", argv)
        _isolate_ci_caches(mp)
        try:
            with redirect_stdout(stdout_buf):
                ci_changes.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                raise subprocess.CalledProcessError(code, argv) from None
    return stdout_buf.getvalue()


def _run_router_in_process(root: Path, base: str, *args: str) -> str:
    """Run ``scripts.ci_changes.main`` in-process against synthetic ``root``."""
    argv = [
        str(root / "scripts" / "ci_changes.py"),
        "--base",
        base,
        "--head",
        "HEAD",
        *args,
    ]
    stdout_buf = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root)
        mp.setattr(sys, "argv", argv)
        _isolate_ci_caches(mp)
        for name in (
            "ci_path",
            "ci_policy_tests",
            "ci_test_targets",
            "docs_test_targets",
            "documentation_targets",
            "os_selection",
            "macos_test_required",
            "package_smoke_required",
            "queue_test_targets",
            "ready_optional_tests",
            "ready_test_selection",
            "repository_guard_targets",
            "routed_suites",
            "routes",
            "select_moves",
            "select_tests",
            "structural_test_targets",
        ):
            orig = getattr(ci_changes, name)
            mp.setattr(ci_changes, name, functools.partial(orig, repository=root))
        try:
            with redirect_stdout(stdout_buf):
                ci_changes.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                raise subprocess.CalledProcessError(code, argv) from None
    return stdout_buf.getvalue()


@pytest.fixture
def empty_routing_checkout(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    template, _ = _ensure_git_template(
        shared_basetemp_cache(tmp_path_factory, "ci-changes"),
        "empty-routing-checkout",
        {},
        allow_empty=True,
    )
    root = tmp_path / "checkout"
    shutil.copytree(template, root, ignore=shutil.ignore_patterns("*.lock"))
    return root


# Every change runs the repository-wide scans (#2425), in the documentation lane
# unless the CLI lane already collects them.
@pytest.mark.parametrize(
    ("paths", "enabled"),
    [
        (
            ["AGENTS.md", "native/README.md", ".github/copilot-instructions.md"],
            {"docs"},
        ),
        (["site_src/api.md", "site_src/commands.md"], {"docs"}),
        (["native/bwa/bwa.c"], {"native", "docs"}),
        # Mockup changes also feed the cross-platform review-server regressions.
        (["gui/mockups/index.html", "site_src/index.md"], {"site", "cli"}),
        (["gui/scripts/site_layout.py"], {"site", "cli"}),
        (["gui/app/shared/config.ts"], {"docs"}),
        (["src/wgsextract_cli/commands/info.py"], {"cli"}),
        (["pixi.lock"], {"cli"}),
        (["scripts/installlab/lab.py"], {"cli"}),
        ([".github/actions/download-cache/action.yml"], {"docs"}),
        ([".pre-commit-config.yaml"], {"docs"}),
        (
            [
                "scripts/ci_bugfix_go_cases.go",
                "scripts/ci_bugfix_node_cases.mjs",
                "scripts/ci_bugfix_node_reporter.mjs",
            ],
            {"docs"},
        ),
        (["install.sh"], {"cli"}),
        (["uninstall.sh"], {"cli"}),
        (["uninstall_windows.bat"], {"cli"}),
        (["scripts/bootstrap_windows_prereqs.ps1"], {"cli"}),
        (["scripts/windows_install_layout.ps1"], {"cli"}),
        (["src/wgsextract_cli/main.py"], {"cli"}),
        (["gui/app/web/packagers/tauri/Cargo.lock"], {"docs"}),
        (
            ["native/bwa/bwa.c", "src/wgsextract_cli/main.py"],
            {"native", "cli"},
        ),
        (["unknown/new-config"], {"cli"}),
    ],
)
def test_757_routes_isolated_and_mixed_prs(paths: list[str], enabled: set[str]) -> None:
    assert {key for key, value in routes(paths).items() if value} == enabled


def test_1495_remote_supervisor_change_runs_native_smoke_not_product_suite() -> None:
    paths = ["scripts/ci_certify_ssh.py"]
    cli = routes(paths)["cli"]
    assert not cli
    lanes = os_selection(paths, select_tests(paths), cli=cli)
    for platform in ("windows", "macos", "ubuntu", "arm64"):
        assert lanes[platform] == ["tests/test_ci_certify_remote.py"]


def test_release_only_lanes_are_not_exported_by_the_pr_router(
    empty_routing_checkout: Path,
) -> None:
    output = _run_router_in_process(empty_routing_checkout, "HEAD")
    assert dict(line.split("=") for line in output.splitlines()) == {
        "cli": "false",
        "docs": "false",
        "docs_tests": "[]",
        "site_validation": "false",
        "native": "false",
        "site": "false",
        "python_files": "[]",
        "routed": "true",
        "setup_checks": "false",
        "package_smoke": "false",
        "move_modules": "[]",
        "optional_tests": "[]",
        "tests": "[]",
        "ci": "false",
        "ci_tests": "[]",
        "queue_runners": "[]",
        "queue_tests": "[]",
        "required_layers": '["generic"]',
        "test_certified": "false",
        "ubuntu_tests": "[]",
        "macos_tests": "[]",
        "windows_tests": "[]",
        "arm64_tests": "[]",
        "ubuntu_smoke": "false",
        "macos_smoke": "false",
        "windows_smoke": "false",
        "arm64_smoke": "false",
    }


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("src/wgsextract_cli/core/contamination.py", "tests/test_contamination.py"),
        (
            "src/wgsextract_cli/commands/qc/contamination.py",
            "tests/test_contamination.py",
        ),
        ("tests/test_contamination.py", "tests/test_contamination.py"),
        ("src/wgsextract_cli/commands/call/gatk.py", "tests/test_vcf_callers.py"),
        ("src/wgsextract_cli/commands/call/freebayes.py", "tests/test_vcf_callers.py"),
        ("tests/test_methylation.py", "tests/test_methylation.py"),
        (
            "src/wgsextract_cli/commands/methylation_hp.py",
            "tests/test_methylation_regions.py",
        ),
    ],
)
def test_1199_optional_tools_follow_affected_test_imports(
    changed: str, expected: str
) -> None:
    selected = select_tests([changed])
    assert expected in selected
    assert expected in routed_suites([changed], selected)


def test_1199_optional_lane_does_not_allocate_for_unrelated_changes() -> None:
    paths = ["tests/test_bwa_mem2.py"]
    assert routed_suites(paths, select_tests(paths)) == []
    assert routed_suites(["README.md"], []) == []
    assert "tests/test_contamination.py" in routed_suites(
        ["scripts/ci_optional_tools.py"], []
    )


@pytest.mark.parametrize(
    "changed", [".github/workflows/pr_ci.yml", "scripts/ci_changes.py"]
)
def test_1199_optional_caller_and_router_changes_exercise_integrations(
    changed: str,
) -> None:
    assert "tests/test_contamination.py" in routed_suites(
        [changed], select_tests([changed])
    )


@pytest.mark.parametrize(
    ("changed", "runtime"),
    [
        ("README.md", False),
        ("gui/app/shared/config.ts", False),
        ("gui/next/tests/jobs.browser.mjs", False),
        ("src/wgsextract_cli/core/contamination.py", True),
    ],
)
def test_queue_routes_runtime_to_smoke_without_full_or_optional_suites(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    changed: str,
    runtime: bool,
) -> None:
    guards = ("tests/test_check_test_locators.py", "tests/test_command_renames.py")
    template, base = _ensure_git_template(
        shared_basetemp_cache(tmp_path_factory, "ci-changes"),
        "queue-smoke-base",
        {
            "tests/test_contamination.py": (
                "from wgsextract_cli.core import contamination\n"
            ),
            "tests/test_server_paths.py": "",
            "tests/test_cli_help.py": "",
            **dict.fromkeys(guards, "REPOSITORY_GUARD = True\n"),
        },
    )
    repo = tmp_path / "repo"
    shutil.copytree(template, repo, ignore=shutil.ignore_patterns("*.lock"))
    path = repo / changed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", changed], check=True)
    subprocess.run([*_FAST_GIT_COMMIT, "change"], cwd=repo, check=True)
    output = _run_router_in_process(
        repo, base, "--queue", "--certified", "linux-x64", "generic"
    )
    lanes = dict(line.split("=", 1) for line in output.splitlines())
    assert json.loads(lanes["queue_runners"]) == (
        ["ubuntu-latest", "windows-latest"] if runtime else []
    )
    for lane in ("ubuntu", "windows", "optional"):
        assert json.loads(lanes[f"{lane}_tests"]) == []
    assert lanes["test_certified"] == "false"
    assert ("tests/test_server_paths.py" in json.loads(lanes["queue_tests"])) is runtime
    # Merged-tree queue runs also guard the compact CLI help budget (#1906).
    assert (
        "tests/test_cli_help.py::test_help_stays_token_efficient"
        in json.loads(lanes["queue_tests"])
    ) is runtime
    # The merged tree's repository scan runs in the queue suite or the docs job.
    guard_suite = "queue_tests" if runtime else "docs_tests"
    assert set(guards) <= set(json.loads(lanes[guard_suite]))


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="workflow steps run in Linux bash"
)
def test_release_only_install_lab_no_longer_needs_a_live_label_lookup(
    tmp_path: Path,
    empty_routing_checkout: Path,
) -> None:
    stage_router(empty_routing_checkout)
    command = workflow_shell("Route the complete PR diff")
    # GitHub's API is the network boundary; git diff and routing run for real.
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    gh.chmod(0o755)
    output = tmp_path / "output"
    environment = _env_without_pythonpath(
        PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        BASE="HEAD",
        HEAD="HEAD",
        PR_NUMBER="954",
        GITHUB_REPOSITORY="WGSExtract/wgsextract-cli",
        GITHUB_OUTPUT=str(output),
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        DRAFT="false",
        EVENT_NAME="pull_request",
        CERT_GENERIC="false",
        CERT_UBUNTU="false",
        CERT_MACOS="false",
        CERT_WINDOWS="false",
        CERT_ARM64="false",
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=empty_routing_checkout,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    selected = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert "install" not in selected
    assert selected["routed"] == "true"


def test_ci_changes_scan_cache_and_summary(
    empty_routing_checkout: Path, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "scan-cache"
    summary_file = tmp_path / "summary.md"
    output = _run_router_in_process(
        empty_routing_checkout,
        "HEAD",
        "--scan-cache",
        str(cache_dir),
        "--summary",
        str(summary_file),
    )
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["routed"] == "true"
    summary = summary_file.read_text(encoding="utf-8")
    assert "Route time:" in summary
    assert "scan_cache=on" in summary


@pytest.mark.parametrize(
    "path",
    [
        "site_src/cli.md",
        "site_src/index.md",
        "site_src/install.md",
        "gui/site_src/index.md",
        "gui/scripts/build_site.py",
        "gui/scripts/site_layout.py",
        "scripts/build_mockup_previews.py",
        "scripts/build_site.py",
        "native/bench/power.py",
        "native/new_python_tool.py",
        "gui/new_python_tool.py",
    ],
)
def test_757_reviewed_test_inputs_never_bypass_pytest(path: str) -> None:
    selected = routes([path])
    assert selected["cli"] or selected["docs"], path
    if path.endswith(".py") and path not in DOCS_ONLY_SCRIPTS:
        assert selected["cli"], path


@pytest.mark.parametrize("source", ["site_src/abbr.toml", "site_src/get.html"])
def test_2871_site_validation_inputs_select_source_checks(source: str) -> None:
    assert "tests/test_ci_site_sources.py" in ci_test_targets([source])
    assert routes([source])["site"]


@pytest.mark.parametrize(
    "source",
    [
        "gui/next/src/routes/learn/Glossary.svelte",
        "gui/next/src/locale.ts",
        "gui/next/src/tasks/routes.ts",
        "gui/next/src/json.ts",
        "gui/next/scripts/build-learn-site.mjs",
        "gui/resources/BuiltinStrings/strings.en.toml",
    ],
)
def test_2871_shared_learn_edits_exercise_the_website_build(source: str) -> None:
    assert routes([source])["site"]


def test_757_every_test_referenced_input_selects_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The checkout is read-only. The router and the assertions independently
    # request the same selections, including the empty set of policy paths.
    @functools.cache
    def selection(
        paths: tuple[str, ...], repository: Path, removed_ci_tests: frozenset[str]
    ) -> list[str] | str:
        return select_tests(
            list(paths), repository=repository, removed_ci_tests=removed_ci_tests
        )

    def cached_selection(
        paths: list[str],
        *,
        repository: Path = ROOT,
        removed_ci_tests: frozenset[str] = frozenset(),
    ) -> list[str] | str:
        return selection(tuple(paths), repository, removed_ci_tests)

    monkeypatch.setattr(ci_changes, "select_tests", cached_selection)
    monkeypatch.setattr(ci_select_tests, "select_tests", cached_selection)
    for path, readers in referenced_inputs().items():
        if ci_path(path):
            assert not routes([path])["cli"], path
            selected_tests = cached_selection([path])
            actual_readers = {
                reader for reader in readers if Path(reader).name.startswith("test_")
            }
            assert selected_tests == "all" or actual_readers <= set(selected_tests), (
                path
            )
            continue
        readers = readers - {
            "tests/test_ci_changes.py",
            "tests/test_ci_landing.py",
            "tests/test_ci_required.py",
            "tests/test_ci_selection.py",
            "tests/test_github_actions_policy.py",
            "tests/test_workflow_readiness.py",
            "tests/test_workflow_paths.py",
        }
        readers = frozenset(
            reader for reader in readers if Path(reader).name.startswith("test_")
        )
        if not readers:
            continue
        if path.endswith(".md") and path not in GENERATED_DOCS:
            continue
        if path in GENERATED_DOCS:
            assert docs_test_targets([path]), path
            continue
        readers -= set(ci_test_targets([path]))
        if not readers:
            continue
        selected = routes([path])
        assert selected["cli"] or selected["docs"], path
        if not selected["cli"]:
            docs_lane = {target.split("::")[0] for target in DOCS_TEST_TARGETS}
            assert readers <= docs_lane | set(repository_guard_targets([path])), (
                path,
                readers,
            )


def test_757_new_test_imports_and_reads_are_discovered_without_a_path_allowlist(
    tmp_path: Path,
) -> None:
    for name in (
        "tests/test_reader.py",
        "gui/site_src/future[raw].json",
        "gui/scripts/future.py",
        "native/bench/future.py",
    ):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    (tmp_path / "tests/test_reader.py").write_text(
        "from pathlib import Path as RootPath\n"
        "from gui.scripts import future\n"
        "ROOT: RootPath = RootPath(__file__).resolve().parents[1]\n"
        "DATA = ROOT / 'gui' / 'site_src' / 'future[raw].json'\n"
        "POWER = ROOT / 'native' / 'bench' / 'future.py'\n"
        "def test_reads_data():\n"
        "    assert DATA.read_text() == ''\n",
        encoding="utf-8",
    )
    inputs = referenced_inputs(tmp_path)
    for path in (
        "gui/site_src/future[raw].json",
        "gui/scripts/future.py",
        "native/bench/future.py",
    ):
        assert path in inputs
        assert routes([path], repository=tmp_path)["cli"], path


def test_1326_drive_like_literals_never_stat_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gui").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_reader.py").write_text(
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "ERROR = 'E: Failed to fetch http://mirror/pool'\n"
        "LOG = Path(ERROR)\n"
        "DRIVE = ROOT / 'E:' / 'pool'\n"
        "DATA = 'gui/future.json'\n",
        encoding="utf-8",
    )
    root = tmp_path.resolve()
    drive_like = root / "E: Failed to fetch http:"
    stat = os.stat

    def repository_stat(
        path: str | os.PathLike[str], *args: Any, **kwargs: Any
    ) -> os.stat_result:
        # Off Windows this prefix stays in the repository, so flag the probe
        # itself; is_dir() can't swallow an AssertionError.
        if Path(path) == drive_like:
            raise AssertionError(f"statted drive-like text: {path}")
        # An unready Windows drive raises WinError 1005 instead of "missing".
        if not Path(path).is_relative_to(root):
            raise OSError(1005, "unrecognized volume", path)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", repository_stat)
        inputs = referenced_inputs(tmp_path)
    assert "gui/future.json" in inputs
    if sys.platform == "win32":  # elsewhere "E:" is an ordinary in-repo name
        assert not any(path.startswith("E:") for path in inputs)


def test_757_deleted_directory_inputs_still_run_their_readers(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "gui").mkdir()
    (tmp_path / "tests/test_copy.py").write_text(
        "import shutil\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "DIRECTORIES = ['gui/site_src']\n"
        "def test_copies(tmp_path):\n"
        "    for name in DIRECTORIES:\n"
        "        shutil.copytree(ROOT / name, tmp_path / name)\n",
        encoding="utf-8",
    )
    assert routes(["gui/site_src/deleted.json"], repository=tmp_path)["cli"]


def test_757_diff_routes_both_sides_of_a_cross_area_rename(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    template, base = _ensure_git_template(
        shared_basetemp_cache(tmp_path_factory, "ci-changes"),
        "cross-area-rename-base",
        {"source.py": "print('hello')\n"},
    )
    repo = tmp_path / "repo"
    shutil.copytree(template, repo, ignore=shutil.ignore_patterns("*.lock"))
    (repo / "native").mkdir()
    subprocess.run(
        ["git", "-C", str(repo), "mv", "source.py", "native/source.py"], check=True
    )
    subprocess.run([*_FAST_GIT_COMMIT, "move"], cwd=repo, check=True)
    output = _run_router_in_process(repo, base)
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["docs"] == "false"
    assert selected["cli"] == "true"
    assert selected["native"] == "true"


@pytest.mark.parametrize(
    ("paths", "validate"),
    [
        (["README.md"], True),
        (["gui/README.md"], True),
        (["docs/nested/guide.md"], True),
        (["gui/docs/CHANGELOG.md"], True),
        (["docs/release-notes/unreleased/2871-site.md"], False),
        (["gui/docs/changelog/unreleased/2871-site.md"], False),
        (["docs/release-notes/v0.17.2.md"], True),
        (["gui/devdocs/architecture.md"], True),
        (["site_src/index.md", "site_src/install.md"], True),
        (["gui/site_src/index.md"], True),
        (["docs/installation.md"], True),
        (["native/deepvariant/README.md"], False),
    ],
)
def test_913_prose_runs_repository_guards_and_checks_published_links(
    paths: list[str], validate: bool
) -> None:
    selected = routes(paths)
    assert not any(selected[area] for area in ("cli", "native", "site"))
    # Prose can reintroduce retired command names (#2425).
    assert selected["docs"]
    assert site_validation(paths) == validate
    assert docs_test_targets(paths) == repository_guard_targets(paths)


# Generators that write references also run the regen and LF line-ending checks.
_REGEN_TESTS = ["tests/test_regen.py", "tests/test_text_newlines.py"]


@pytest.mark.parametrize(
    ("path", "targets"),
    [
        ("site_src/api.md", ["tests/test_site_references.py"]),
        ("site_src/commands.md", ["tests/test_site_references.py"]),
        ("site_src/cli.md", ["tests/test_site_references.py"]),
        ("scripts/regen.py", _REGEN_TESTS),
        ("scripts/bump_version.py", ["tests/test_bump_version.py"]),
        (
            "scripts/gen_api_docs.py",
            ["tests/test_site_references.py"],
        ),
        (
            "docs/data/configuration-guide.md",
            ["tests/test_site_references.py"],
        ),
        (
            "scripts/gen_config_docs.py",
            ["tests/test_site_references.py"],
        ),
        (
            "scripts/ci_changes.py",
            [
                "tests/test_ci_changes.py",
                "tests/test_ci_landing.py",
                "tests/test_ci_required.py",
                "tests/test_github_actions_policy.py",
                "tests/test_workflow_readiness.py",
                "tests/test_workflow_paths.py",
            ],
        ),
        (
            "scripts/build_mockup_previews.py",
            ["tests/test_build_mockup_previews.py"],
        ),
    ],
)
def test_913_light_checks_run_only_for_their_own_inputs(
    path: str, targets: list[str]
) -> None:
    selected = routes([path])
    if path == "scripts/build_mockup_previews.py":
        # Its non-light imported readers now run in the product lane.
        assert selected["cli"]
    else:
        assert not selected["cli"]
        assert selected["docs"]
    assert docs_test_targets([path]) == [
        *targets,
        *repository_guard_targets([path]),
    ]


def test_1531_help_cache_source_runs_product_tests() -> None:
    paths = ["src/wgsextract_cli/cli/help_index.py"]
    assert routes(paths)["cli"]
    assert "tests/test_help_index.py" in docs_test_targets(paths)


@pytest.mark.parametrize(
    "paths",
    [
        ["src/wgsextract_cli/commands/info.py"],
        ["src/wgsextract_cli/api/__init__.py", "site_src/api.md"],
        ["src/wgsextract_cli/cli/help.py", "site_src/commands.md", "site_src/cli.md"],
    ],
)
def test_913_cli_lane_owns_freshness_without_duplicate_docs_pytest(
    paths: list[str],
) -> None:
    selected = routes(paths)
    assert selected["cli"]
    assert docs_test_targets(paths, cli=selected["cli"]) == []
    assert selected["docs"] == site_validation(paths)


def area_run(
    run_id: int,
    created_at: str,
    *,
    action: str = "ready_for_review",
    draft: bool = False,
    status: str = "completed",
) -> dict[str, Any]:
    title = f"PR area checks / {action} / {'draft' if draft else 'ready'}"
    # The Actions API reports the run-name as both `name` and `display_title`.
    return {
        "id": run_id,
        "name": title,
        "path": ".github/workflows/pr_ci.yml",
        "event": "pull_request",
        "head_sha": "same-head",
        "display_title": title,
        "created_at": created_at,
        "status": status,
        "conclusion": "success" if status == "completed" else None,
        "pull_requests": [{"number": 802}],
    }


# GitHub Actions runs these workflow steps in Linux's bash 5. On Windows "bash"
# is WSL's launcher, with no distribution installed, and macOS's bash 3.2
# fails on an empty "${flags[@]}" under `set -u`.
LINUX_BASH = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="workflow steps run in Linux bash"
)


def workflow_shell(step_name: str) -> str:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pr_ci.yml"
    ).read_text(encoding="utf-8")
    step = workflow.split(f"      - name: {step_name}\n", 1)[1]
    lines = re.split(r"^        run: (?:&[\w-]+ )?\|\n", step, maxsplit=1, flags=re.M)[
        1
    ].splitlines()
    command = []
    for line in lines:
        if line and not line.startswith("          "):
            break
        command.append(line[10:])
    return "\n".join(command)


@LINUX_BASH
def test_1551_ci_policy_runs_selected_tests_on_workers_in_a_fresh_checkout(
    tmp_path: Path,
) -> None:
    test = tmp_path / "tests" / "test_policy_input.py"
    test.parent.mkdir()
    test.write_text(
        "import os\n"
        "def test_temp_input(tmp_path):\n"
        " assert os.environ.get('PYTEST_XDIST_WORKER')\n"
        " assert tmp_path.is_dir()\n",
        encoding="utf-8",
    )
    script = workflow_shell("Run affected CI policy and routing tests")
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "CI_TESTS": json.dumps(["tests/test_policy_input.py"])},
        text=True,
        encoding="utf-8",
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out" / "ci-policy").is_dir()


@LINUX_BASH
@pytest.mark.parametrize("base", ["HEAD", "not-a-git-revision"])
def test_802_router_exception_cannot_be_hidden_by_the_summary_pipeline(
    tmp_path: Path, empty_routing_checkout: Path, base: str
) -> None:
    stage_router(empty_routing_checkout)
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-c", workflow_shell("Route the complete PR diff")],
        cwd=empty_routing_checkout,
        env=_env_without_pythonpath(
            BASE=base,
            HEAD="HEAD",
            PR_NUMBER="",
            DRAFT="false",
            GITHUB_OUTPUT=str(output),
            GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if base == "HEAD":
        assert result.returncode == 0
        assert "routed=true" in output.read_text(encoding="utf-8")
    else:
        assert result.returncode != 0
        assert not output.exists()


@pytest.mark.parametrize(
    ("path", "selected"),
    [
        ("src/wgsextract_cli/commands/info.py", False),
        ("src/wgsextract_cli/core/alignment.py", False),
        ("src/wgsextract_cli/cli/parser.py", True),
        ("src/wgsextract_cli/cli/registration/align.py", True),
        ("gui/app/shared/config.ts", True),
        ("packaging/windows/pin.py", True),
        ("install.sh", True),
        ("pixi.lock", True),
        (".github/workflows/os_tests.yml", True),
        ("gui/README.md", False),
    ],
)
def test_1045_setup_heavy_checks_follow_their_inputs(path: str, selected: bool) -> None:
    assert setup_checks([path]) is selected


def test_1229_release_helper_edits_run_only_the_ci_policy_lane() -> None:
    paths = [
        "scripts/ci_release_latest.py",
        "tests/test_ci_release_latest.py",
        ".github/workflows/release.yml",
    ]
    for changed in [*([path] for path in paths), paths]:
        assert not routes(changed)["cli"], changed
        assert "tests/test_ci_release_latest.py" in ci_test_targets(changed), changed


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/wgsextract_cli/commands/call/bcftools.py", "tests/test_vcf_basic.py"),
        ("src/wgsextract_cli/commands/call/setup.py", "tests/test_vcf_callers.py"),
        ("src/wgsextract_cli/commands/annotate/custom.py", "tests/test_vcf_basic.py"),
        ("src/wgsextract_cli/commands/vcf/inputs.py", "tests/test_vcf_commands.py"),
    ],
)
def test_2836_mixed_vcf_task_modules_use_absolute_imports_and_select_tests(
    path: str, expected: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / path).read_text(encoding="utf-8"))
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level
    ], path
    selected = select_tests([path], repository=root)
    assert selected == "all" or expected in selected


@pytest.mark.parametrize(
    "path",
    ["scripts/ci_select_tests.py", "scripts/check_env_settings_allowlist.json"],
)
def test_2836_policy_edits_do_not_select_vcf_tool_integration_tests(path: str) -> None:
    selected = ci_test_targets([path])
    assert "tests/test_ci_changes.py" in selected
    assert "tests/test_vcf_basic.py" not in selected
    runtime_selected = select_tests(["src/wgsextract_cli/commands/annotate/custom.py"])
    assert isinstance(runtime_selected, list)
    assert "tests/test_vcf_basic.py" in runtime_selected


def test_1874_release_certification_fixture_stays_in_the_ci_policy_lane() -> None:
    paths = ["tests/ci_certify_helpers.py"]
    assert not routes(paths)["cli"]
    assert isinstance(select_tests(paths), list)
    assert "tests/test_ci_certify.py" in ci_test_targets(paths)


def test_1373_main_push_dedupe_edits_run_the_cache_regressions() -> None:
    for path in ("scripts/ci_merge_group_passes.py", "scripts/ci_run_tests.py"):
        assert not routes([path])["cli"], path
        assert "tests/test_ci_test_cache.py" in ci_test_targets([path]), path
    workflow = [".github/workflows/os_tests.yml"]
    assert "tests/test_github_actions_policy.py" in ci_test_targets(workflow)


CODEQL_SCOPE = Path(__file__).resolve().parents[1] / "scripts/ci_codeql_scope.py"


def codeql_scope(repo: Path, *args: str, in_process: bool = True) -> list[str]:
    argv = [str(CODEQL_SCOPE), *args]
    if in_process:
        stdout_buf = io.StringIO()
        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(repo)
            mp.setattr(sys, "argv", argv)
            try:
                with redirect_stdout(stdout_buf):
                    ci_codeql_scope.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                if code != 0:
                    raise subprocess.CalledProcessError(code, argv) from None
        output = stdout_buf.getvalue()
    else:
        result = subprocess.run(
            [sys.executable, *argv],
            cwd=repo,
            env=_env_without_pythonpath(),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        output = result.stdout
    key, _, value = output.strip().partition("=")
    assert key == "analyze"
    languages: list[str] = json.loads(value)
    return languages


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ({"src/pkg/mod.py": "x = 2\n"}, ["python"]),
        ({"docs/guide.md": "changed\n"}, []),
        ({"tests/fixtures/data.json": "{}\n"}, ["javascript-typescript"]),
        # Rust is not scanned by CodeQL (owner decision, 2026-11-24).
        ({"crate/src/main.rs": "fn main() {}\n"}, []),
        ({"crate/tauri.conf.json": "{}\n"}, ["javascript-typescript"]),
        (
            {"tools/check/action.yml": "runs: {}\n"},
            ["javascript-typescript", "actions"],
        ),
        (
            {".github/codeql/config.txt": "x\n"},
            ["python", "javascript-typescript", "actions"],
        ),
    ],
)
def test_1373_codeql_pr_analyzes_only_the_languages_it_touches(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    changed: dict[str, str],
    expected: list[str],
) -> None:
    template, base = _ensure_git_template(
        shared_basetemp_cache(tmp_path_factory, "ci-changes"),
        "codeql-base",
        {"src/pkg/mod.py": "x = 1\n", "crate/Cargo.toml": "[package]\n"},
    )
    repo = tmp_path / "repo"
    shutil.copytree(template, repo, ignore=shutil.ignore_patterns("*.lock"))
    for name, text in changed.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run([*_FAST_GIT_COMMIT, "c"], cwd=repo, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, encoding="utf-8"
    ).strip()
    use_in_process = expected != ["python"]
    assert (
        codeql_scope(repo, "--base", base, "--head", head, in_process=use_in_process)
        == expected
    )
    # Pushes and the nightly schedule keep every language.
    assert codeql_scope(repo, "--all", in_process=use_in_process) == [
        "python",
        "javascript-typescript",
        "actions",
    ]


def test_codeql_languages_match_extractor_table() -> None:
    assert set(LANGUAGES) == set(EXTENSIONS)
    assert "rust" not in LANGUAGES


def test_2425_gui_test_only_change_runs_retired_command_scan_in_docs_lane() -> None:
    # #2386 added only a gui/next/tests/*.ts file listing retired op names and
    # merged red main. The guard's allowlist now names that file, so use one it
    # never reads.
    paths = ["gui/next/tests/retired-op-labels.test.ts"]
    assert not any(
        "tests/test_command_renames.py" in readers
        for pattern, readers in referenced_inputs(ROOT).items()
        if paths[0] == pattern or fnmatch.fnmatchcase(paths[0], pattern)
    )
    assert "tests/test_command_renames.py" in select_tests(paths)
    assert "tests/test_command_renames.py" in docs_test_targets(paths)
    assert {area for area, enabled in routes(paths).items() if enabled} == {"docs"}


def test_2425_guard_read_does_not_start_cli_lane_for_mixed_docs_diff() -> None:
    # The allowlist literal links this file to the guard; that read alone
    # must not start the CLI matrix when paired with a docs-lane input.
    paths = ["gui/next/tests/humanised-labels.test.ts", "scripts/regen.py"]
    assert routes(paths)["cli"] is False


@pytest.mark.parametrize(
    ("changed", "cli"),
    [("src/wgsextract_cli/core/contamination.py", True), (".gitattributes", False)],
)
def test_2425_merge_queue_suite_runs_repository_guards(changed: str, cli: bool) -> None:
    # Queued lanes run no selected targets, so the queue suite checks the merged tree.
    paths = [changed]
    assert routes(paths)["cli"] is cli
    assert queue_windows_required(paths)
    assert set(repository_guard_targets(paths)) <= set(queue_test_targets(paths))


def test_2425_markdown_only_change_runs_repository_guards_without_cli_lane() -> None:
    paths = ["docs/developer_setup.md"]
    assert select_tests(paths) == repository_guard_targets(paths)
    assert docs_test_targets(paths) == repository_guard_targets(paths)
    assert {area for area, enabled in routes(paths).items() if enabled} == {"docs"}


_ROOT_SOURCE = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"


@pytest.mark.parametrize(
    ("source", "scans"),
    [
        ("os.walk(ROOT)", True),
        ("def scan(root):\n    os.walk(root)\nscan(ROOT)", True),
        ("ROOT.rglob('*.ts')", True),
        ("ROOT.glob('**/*.md')", True),
        ("glob.iglob(pattern, root_dir=ROOT, recursive=True)", True),
        ("subprocess.run(['git', 'ls-files'], cwd=ROOT)", True),
        ("ROOT.glob('*.toml')", False),
        ("(ROOT / 'src').rglob('*.py')", False),
        ("def scan(root):\n    os.walk(root)\nscan(ROOT / 'docs')", False),
    ],
)
def test_2425_repository_scan_detector(source: str, scans: bool) -> None:
    test = ROOT / "tests" / "test_synthetic.py"
    assert scans_repository(test, _ROOT_SOURCE + source) is scans


def test_2425_repository_wide_scans_are_declared_repository_guards() -> None:
    """A test scanning the whole checkout must run for changes anywhere."""
    scans = {
        test.relative_to(ROOT).as_posix()
        for test in repository_test_modules(ROOT)
        if scans_repository(test, test.read_text(encoding="utf-8"))
    }
    assert "tests/test_command_renames.py" in scans
    assert scans <= marked_test_modules(ROOT, "REPOSITORY_GUARD"), (
        "Mark repository-wide scans with REPOSITORY_GUARD = True"
    )


@pytest.mark.parametrize(
    ("paths", "expected_workflows", "expected_next_browser", "expected_daemon_only"),
    [
        (
            [
                "gui/examples/WGSExtract/scripts/windows/run-wgsextract-env.ps1",
                "gui/app/tests/wgsextract-missing-pixi-environment.test.mjs",
            ],
            False,
            False,
            False,
        ),
        (["gui/app/web/packagers/tauri/src/main.rs"], False, False, False),
        (["gui/tools/tasks.py", "gui/scripts/dev_setup.sh"], False, False, False),
        (["gui/app/web/src/server/action-runner.ts"], False, False, False),
        (["gui/app/scripts/verify-viewer-offline.mjs"], False, False, False),
        (["gui/app/scripts/run-node-tests.mjs"], False, False, False),
        (["gui/app/scripts/test-workers.mjs"], False, False, False),
        ([".github/workflows/gui-dev-setup.yml"], True, False, False),
        ([".github/workflows/gui-ci.yml"], True, True, False),
        ([".github/actions/setup-gui/action.yml"], True, True, False),
        (["gui/next/src/routes/library/model.ts"], False, True, False),
        (["gui/app/shared/localization.ts"], False, True, False),
        (["gui/app/scripts/build-web-assets.mjs"], False, True, False),
        (["gui/resources/BuiltinStrings/strings.en.toml"], False, True, False),
        (["daemon/cmd/wgsextractd/main.go"], False, False, True),
        (["gui/app/scripts/wgsextractd-bin.mjs"], False, False, True),
        (
            [
                "daemon/cmd/wgsextractd/main.go",
                "gui/next/src/routes/library/model.ts",
            ],
            False,
            True,
            False,
        ),
        (["policy/defaults/clinical.json"], False, True, False),
        (["scripts/ancestry_reference/regions.py"], False, True, False),
        (["src/wgsextract_cli/server/openapi.py"], False, True, False),
        (["unknown/gui-input.txt"], False, True, False),
    ],
)
def test_2292_gui_ci_routes_gates_workflows_and_next_browser_fail_open(
    paths: list[str],
    expected_workflows: bool,
    expected_next_browser: bool,
    expected_daemon_only: bool,
) -> None:
    assert gui_ci_routes(paths) == {
        "workflows": expected_workflows,
        "next_browser": expected_next_browser,
        "next_browser_daemon_only": expected_daemon_only,
    }


@pytest.mark.parametrize(
    ("paths", "expected_build_packages"),
    [
        (["tests/test_windows_arm64.py"], False),
        (["tests/test_pixi_hash_restore.py", "docs/developer_setup.md"], False),
        (["packaging/windows-arm64/python313-dev-wheels.txt"], False),
        (
            [
                "tests/test_windows_arm64.py",
                "packaging/windows-arm64/README.md",
                "gui/next/src/App.svelte",
                "daemon/cmd/wgsextractd/main.go",
                ".github/workflows/pr_ci.yml",
            ],
            False,
        ),
        # Real Windows ARM64 qualification inputs must run full package builds:
        # windows_arm64.py is bundled into FastQC; restore_pixi_hashes.py is
        # invoked by install_candidate.ps1.
        (["src/wgsextract_cli/core/windows_arm64.py"], True),
        (["scripts/restore_pixi_hashes.py"], True),
        (["packaging/windows-arm64/install_candidate.ps1"], True),
        (["packaging/windows-arm64/recipes/samtools/recipe.yaml"], True),
        (["packaging/windows/compat/getopt.h"], True),
        (["packaging/windows/upstream.yaml"], True),
        (["scripts/audit_windows_arm64.ps1"], True),
        (["scripts/qualify_windows_arm64_process.ps1"], True),
        ([".github/workflows/windows_arm64.yml"], True),
        ([".github/actions/setup-pixi/action.yml"], True),
        ([".github/actions/setup-vcpkg-arm64/action.yml"], True),
        # Unknown scripts, native, packaging, src, lockfiles, workflows, and root paths fail open.
        (
            ["tests/test_windows_arm64.py", ".github/workflows/new-arm64-build.yml"],
            True,
        ),
        (["packaging/mimalloc/recipe.yaml"], True),
        (["native/pairhmm/kernel.c"], True),
        (["scripts/some_new_helper.py"], True),
        (["src/wgsextract_cli/core/dependencies.py"], True),
        (["pyproject.toml"], True),
        (["pixi.lock"], True),
        (["unknown/new-arm64-input.bin"], True),
    ],
)
def test_2292_windows_arm64_routes_splits_python_tests_from_package_rebuilds(
    paths: list[str], expected_build_packages: bool
) -> None:
    assert windows_arm64_routes(paths) == {"build_packages": expected_build_packages}


def test_2292_windows_arm64_cli_mode_writes_outputs_on_two_dot_diff(
    empty_routing_checkout: Path, tmp_path: Path
) -> None:
    test_file = empty_routing_checkout / "tests/test_windows_arm64.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", test_file.relative_to(empty_routing_checkout).as_posix()],
        cwd=empty_routing_checkout,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Edit Windows ARM64 Python test",
        ],
        cwd=empty_routing_checkout,
        check=True,
    )
    output = tmp_path / "windows-arm64-output.txt"
    stdout = _run_ci_changes_in_process(
        empty_routing_checkout,
        "--windows-arm64",
        "--base",
        "HEAD^1",
        "--head",
        "HEAD",
        "--output",
        str(output),
    )
    expected = "build_packages=false\n"
    assert stdout == expected
    assert output.read_text(encoding="utf-8") == expected


def test_2292_gui_ci_cli_mode_writes_outputs_on_two_dot_diff(
    empty_routing_checkout: Path, tmp_path: Path
) -> None:
    script = empty_routing_checkout / "gui/examples/WGSExtract/scripts/sample.ps1"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("Write-Output 'ok'\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", script.relative_to(empty_routing_checkout).as_posix()],
        cwd=empty_routing_checkout,
        check=True,
    )
    subprocess.run(
        [*_FAST_GIT_COMMIT, "Edit GUI example script"],
        cwd=empty_routing_checkout,
        check=True,
    )
    output = tmp_path / "gui-output.txt"
    stdout = _run_ci_changes_in_process(
        empty_routing_checkout,
        "--gui",
        "--base",
        "HEAD^1",
        "--head",
        "HEAD",
        "--output",
        str(output),
    )
    expected = "workflows=false\nnext_browser=false\nnext_browser_daemon_only=false\n"
    assert stdout == expected
    assert output.read_text(encoding="utf-8") == expected


def test_2292_required_layers_follow_arm64_platform_relevance() -> None:
    pure_python = ["src/wgsextract_cli/core/microarray/formats.py"]
    pure_lanes = os_selection(pure_python, ["tests/test_table_writer.py"], cli=True)
    assert "linux-arm64" not in required_layers(pure_lanes, optional_tools=False)

    platform_edit = ["src/wgsextract_cli/core/dependencies.py"]
    platform_lanes = os_selection(
        platform_edit, ["tests/test_table_writer.py"], cli=True
    )
    assert "linux-arm64" in required_layers(platform_lanes, optional_tools=False)


def _git_commit_in(root: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run([*_FAST_GIT_COMMIT, message], cwd=root, check=True)


def _ready_router_outputs(root: Path, base: str) -> dict[str, str]:
    stdout = _run_router_in_process(root, base, "--ready")
    return dict(line.split("=", 1) for line in stdout.splitlines())


def _minimal_ready_repo(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    files: dict[str, str],
) -> tuple[Path, str]:
    template, base = _ensure_git_template(
        shared_basetemp_cache(tmp_path_factory, "ci-changes"),
        "minimal-ready-base",
        {
            "src/wgsextract_cli/__init__.py": "",
            "tests/test_imputation.py": "def test_imputation():\n    pass\n",
            "tests/test_table_writer.py": "def test_writer():\n    pass\n",
        },
    )
    root = tmp_path / "repo"
    shutil.copytree(template, root, ignore=shutil.ignore_patterns("*.lock"))
    if files:
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git_commit_in(root, "extra base")
        base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()
    return root, base


def test_2292_ready_router_keeps_arm64_for_imputation_only_change(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    root, base = _minimal_ready_repo(tmp_path, tmp_path_factory, {})
    (root / "tests/test_imputation.py").write_text(
        "def test_imputation():\n    assert True\n", encoding="utf-8"
    )
    _git_commit_in(root, "Edit imputation test")

    selected = _ready_router_outputs(root, base)
    assert "tests/test_imputation.py" in json.loads(selected["arm64_tests"])
    assert "linux-arm64" in json.loads(selected["required_layers"])


def test_2292_ready_router_keeps_arm64_for_unknown_path_fallback(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    root, base = _minimal_ready_repo(tmp_path, tmp_path_factory, {})
    unknown = root / "unknown/new-config"
    unknown.parent.mkdir(parents=True, exist_ok=True)
    unknown.write_text("setting = 1\n", encoding="utf-8")
    _git_commit_in(root, "Add unknown config")

    selected = _ready_router_outputs(root, base)
    arm64_tests = json.loads(selected["arm64_tests"])
    assert arm64_tests == json.loads(selected["ubuntu_tests"])
    assert "tests/test_table_writer.py" in arm64_tests
    assert "linux-arm64" in json.loads(selected["required_layers"])


def test_2292_ready_router_keeps_arm64_for_unproven_product_module_deletion(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    root, base = _minimal_ready_repo(
        tmp_path,
        tmp_path_factory,
        {
            "src/wgsextract_cli/core/__init__.py": "",
            "src/wgsextract_cli/core/removed_module.py": "VALUE = 1\n",
        },
    )
    (root / "src/wgsextract_cli/core/removed_module.py").unlink()
    _git_commit_in(root, "Delete product module")

    selected = _ready_router_outputs(root, base)
    arm64_tests = json.loads(selected["arm64_tests"])
    assert arm64_tests == json.loads(selected["ubuntu_tests"])
    assert "tests/test_table_writer.py" in arm64_tests
    assert "linux-arm64" in json.loads(selected["required_layers"])


@pytest.mark.parametrize("path", ["docs/installation.md", "gui/site_src/index.md"])
def test_2787_install_and_gui_sources_select_precommit_validation(path: str) -> None:
    import yaml

    config = yaml.safe_load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hook = next(
        hook
        for repo in config["repos"]
        for hook in repo["hooks"]
        if hook["id"] == "validate-site-sources"
    )

    assert re.search(hook["files"], path)


def test_2787_installation_only_changes_select_site_validation() -> None:
    paths = ["docs/installation.md"]
    assert site_validation(paths)
    selected = routes(paths)
    assert selected["docs"]
    assert not selected["cli"]


def test_ready_portable_all_agrees_with_macos_certifier(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import ci_certify

    root, base = _minimal_ready_repo(
        tmp_path,
        tmp_path_factory,
        {
            "pyproject.toml": "# initial configuration\n",
            "tests/test_macos_spawn.py": "def test_native():\n    pass\n",
        },
    )
    (root / "pyproject.toml").write_text(
        "# portable configuration change\n", encoding="utf-8"
    )
    _git_commit_in(root, "portable configuration")
    outputs = _ready_router_outputs(root, base)
    assert "tests/test_macos_spawn.py" in json.loads(outputs["tests"])
    assert outputs["macos_tests"] == "[]"
    assert "macos-arm64" not in json.loads(outputs["required_layers"])
    monkeypatch.chdir(root)
    selected = ci_certify.head_selection(base, "HEAD", "macos-arm64")
    assert selected.affected == "all"
    assert selected.platform_targets == []
    from scripts import ci_capacity_macos

    for name in (
        "routes",
        "select_tests",
        "ready_test_selection",
        "os_selection",
        "macos_test_required",
    ):
        monkeypatch.setattr(
            ci_capacity_macos,
            name,
            functools.partial(getattr(ci_capacity_macos, name), repository=root),
        )
    result = ci_capacity_macos.forecast(
        "owner/repo",
        {"base": {"sha": base, "ref": "main"}, "head": {"sha": "HEAD"}},
        lambda _: {
            "files": [
                {
                    "filename": "pyproject.toml",
                    "status": "modified",
                    "patch": "+portable configuration change",
                }
            ]
        },
        check_certificate=False,
    )
    assert ci_capacity_macos.AREA not in result


def test_ready_real_portable_tabix_sweep_skips_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "src/wgsextract_cli/core/_tabix_sweep.py"
    # Replay this real file list through --ready using the current repository's
    # real selector and sources, not a synthetic subset of its dependencies.
    monkeypatch.setattr(ci_changes, "changed_entries", lambda *_: [("M", path)])
    monkeypatch.setattr(ci_changes, "select_moves", lambda *_args, **_kwargs: None)
    outputs = _ready_router_outputs(ROOT, "HEAD")
    assert "tests/test_task_parameter_pickle_compatibility.py" in json.loads(
        outputs["tests"]
    )
    assert outputs["macos_tests"] == "[]"


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/inspect/vcf.py",
        "src/wgsextract_cli/commands/call/clair3_runtime.py",
    ],
)
def test_ready_macos_subset_and_full_local_certificate(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import ci_certify
    from scripts.ci_select_tests import SMOKE_TESTS, ready_test_selection

    monkeypatch.setattr(ci_changes, "changed_entries", lambda *_: [("M", path)])
    monkeypatch.setattr(ci_changes, "select_moves", lambda *_args, **_kwargs: None)
    before = ready_test_selection([path], select_tests([path]))
    output = _ready_router_outputs(ROOT, "HEAD")
    after = json.loads(output["macos_tests"])
    assert set(SMOKE_TESTS) <= set(after)
    assert json.loads(output["ubuntu_tests"]) == before
    assert json.loads(output["windows_tests"]) == before
    if path.endswith("inspect/vcf.py"):
        assert set(after) < set(before) | set(SMOKE_TESTS)
        assert "tests/test_temp_directory.py" in after
        assert "tests/test_clair3_package.py" in after
        assert "tests/test_task_parameter_pickle_compatibility.py" not in after
    else:
        dependents = select_tests([path], known_only=True)
        assert set(before).intersection(dependents) <= set(after)
    monkeypatch.setattr(ci_certify, "changed_entries", lambda *_: [("M", path)])
    certified = ci_certify.head_selection(
        "HEAD", "HEAD", "macos-arm64"
    ).platform_targets
    assert set(certified) == set(select_tests([path])) | set(SMOKE_TESTS)
    assert set(after) <= set(certified)
