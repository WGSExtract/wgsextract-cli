"""Regression coverage for #914's user-visible selected test list."""

from __future__ import annotations

import functools
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from scripts import (
    ci_changes,
    ci_run_tests,
    ci_select_tests,
    ci_test_dependencies,
)
from scripts.ci_changes import documentation_targets, queue_test_targets, routes
from scripts.ci_dependency_fanout import report
from scripts.ci_optional_tools import routed_suites
from scripts.ci_select_replay import failed_test_files
from scripts.ci_select_tests import (
    arm64_platform_relevant,
    ci_path,
    ci_policy_tests,
    ci_test_targets,
    import_graph,
    os_selection,
    package_smoke_required,
    ready_test_selection,
    select_tests,
)
from scripts.ci_test_dependencies import (
    ROOT,
    docs_test_targets,
    repository_guard_targets,
)
from scripts.ci_test_tiers import shared_fake_data
from tests.ci_routing_helpers import stage_router
from tests.ci_selection_helpers import _isolate_ci_caches as _isolate_ci_caches
from tests.ci_selection_helpers import repository as repository

CI_POLICY = True

_FAST_GIT_COMMIT = [
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "user.name=CI Test",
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

_PACKAGE_SMOKE_TEMPLATE_FILES = {
    "pyproject.toml": '[build-system]\nrequires = ["hatchling"]\n',
    "scripts/gen_server_openapi.py": (
        "from wgsextract_cli.server.http_api import openapi_document\n"
    ),
    "src/wgsextract_cli/__init__.py": "",
    "src/wgsextract_cli/main.py": (
        "from . import entry_helper\n\ndef main() -> None:\n    entry_helper.boot()\n"
    ),
    "src/wgsextract_cli/entry_helper.py": "def boot() -> None:\n    pass\n",
    "src/wgsextract_cli/server/__init__.py": "",
    "src/wgsextract_cli/server/http_api.py": (
        "from . import reference_probe\n"
        "def openapi_document() -> dict[str, object]:\n"
        "    return {'probe': reference_probe}\n"
    ),
    "src/wgsextract_cli/server/reference_probe.py": "def probe() -> None:\n    pass\n",
    "src/wgsextract_cli/isolated_worker.py": "VALUE = 1\n",
    "docs/guide.md": "initial docs\n",
}


def _env_without_pythonpath() -> dict[str, str]:
    """Return a child environment stripped of ``PYTHONPATH`` for standalone script runs."""
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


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


def _run_ci_run_tests_in_process(selection: list[str]) -> tuple[int, str]:
    """Run ``scripts.ci_run_tests.main`` in-process and assert pixi is not spawned."""
    argv = [
        str(ROOT / "scripts/ci_run_tests.py"),
        "--selection",
        json.dumps(selection),
    ]
    stdout_buf = io.StringIO()

    def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ci_run_tests must skip without spawning pixi")

    code = 0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "argv", argv)
        mp.setattr(ci_run_tests.subprocess, "run", _forbid_subprocess)
        try:
            with redirect_stdout(stdout_buf):
                ci_run_tests.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, stdout_buf.getvalue()


@pytest.fixture(scope="module")
def _package_smoke_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str]:
    """Build the base synthetic repository once per worker for package-smoke diff cases."""
    repo_dir = tmp_path_factory.mktemp("pkg_smoke_git_template")
    for rel, content in _PACKAGE_SMOKE_TEMPLATE_FILES.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "init", "-q"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(
        ["git", "config", "maintenance.auto", "false"], cwd=repo_dir, check=True
    )
    subprocess.run(["git", "config", "gc.auto", "0"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run([*_FAST_GIT_COMMIT, "base"], cwd=repo_dir, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True, encoding="utf-8"
    ).strip()
    return repo_dir, head


@pytest.mark.parametrize(
    "source",
    ["src/wgsextract_cli/main.py", "src/wgsextract_cli/commands/inspect/vcf.py"],
)
def test_ci_selection_helpers_keep_tree_scan_but_not_cache_tests(source: str) -> None:
    selected = select_tests([source], repository=ROOT)
    assert selected != "all"
    assert "tests/test_ci_embedded_scan_superset.py" in selected
    assert "tests/test_ci_scan_cache.py" not in selected
    assert "tests/test_cli_parser.py" in selected


@pytest.mark.parametrize(
    "source",
    [
        "tests/ci_selection_helpers.py",
        "scripts/ci_select_tests.py",
        "scripts/ci_test_dependencies.py",
        "scripts/ci_moves.py",
        "scripts/ci_changes.py",
    ],
)
def test_ci_selection_helpers_keep_cache_and_repository_consumers(source: str) -> None:
    selected = select_tests([source], repository=ROOT)
    assert selected != "all"
    assert {
        "tests/test_ci_selection.py",
        "tests/test_ci_scan_cache.py",
        "tests/test_ci_embedded_scan_superset.py",
        "tests/test_ci_embedded_scripts.py",
        "tests/test_ci_moves.py",
    } <= set(selected)


@pytest.mark.parametrize(
    ("consumer", "direct_helper"),
    [
        ("tests.test_ci_selection", "tests.ci_selection_helpers"),
        ("tests.test_ci_scan_cache", "tests.ci_selection_helpers"),
        ("tests.test_ci_embedded_scan_superset", "tests.test_ci_selection"),
        ("tests.test_ci_embedded_scripts", "tests.test_ci_selection"),
        ("tests.test_ci_moves", "tests.test_ci_selection"),
    ],
)
def test_ci_selection_helpers_preserve_import_edges(
    consumer: str, direct_helper: str
) -> None:
    graph = import_graph(ROOT)
    assert direct_helper in graph.import_edges[consumer]
    assert "tests.ci_selection_helpers" in graph.reaches(consumer, imports_only=True)


def test_ci_selection_helpers_keep_scanner_dependencies_without_cli_dispatch() -> None:
    graph = import_graph(ROOT)
    assert {
        "scripts.ci_changes",
        "scripts.ci_moves",
        "scripts.ci_select_tests",
        "scripts.ci_test_dependencies",
    } <= graph.import_edges["tests.ci_selection_helpers"]
    assert "tests.test_ci_selection" not in graph.reaches(
        "tests.test_ci_scan_cache", imports_only=True
    )


@pytest.mark.parametrize(
    "source",
    ["src/wgsextract_cli/main.py", "src/wgsextract_cli/commands/inspect/vcf.py"],
)
def test_pytester_helpers_remove_only_incidental_cli_dependencies(source: str) -> None:
    selected = select_tests([source], repository=ROOT)
    assert selected != "all"
    assert "tests/test_server_shared_data.py" not in selected
    assert "tests/test_microarray_template_cache.py" not in selected
    # The cache-identity test really imports realign modules; keep its CLI edges.
    assert "tests/test_process_memory.py" in selected
    assert "tests/test_cli_parser.py" in selected


def test_pytester_helpers_keep_ci_policy_and_all_environment_consumers() -> None:
    source = "tests/pytester_helpers.py"
    assert ci_path(source, repository=ROOT)
    selected = select_tests([source], repository=ROOT)
    assert selected != "all"
    assert ci_policy_tests(ROOT) <= set(selected)
    assert {
        "tests/test_ci_scheduling.py",
        "tests/test_server_shared_data.py",
        "tests/test_microarray_template_cache.py",
        "tests/test_process_memory.py",
    } <= set(selected)


@pytest.mark.parametrize(
    ("source", "consumer"),
    [
        ("scripts/ci_test_tiers.py", "tests/test_server_shared_data.py"),
        ("scripts/ci_select_tests.py", "tests/test_server_shared_data.py"),
        (
            "tests/microarray_template_cache.py",
            "tests/test_microarray_template_cache.py",
        ),
        ("tests/test_realign.py", "tests/test_process_memory.py"),
        ("tests/test_realign_resume.py", "tests/test_process_memory.py"),
    ],
)
def test_pytester_helpers_preserve_real_consumer_dependencies(
    source: str, consumer: str
) -> None:
    selected = select_tests([source], repository=ROOT)
    assert selected != "all"
    assert consumer in selected


def test_pytester_helpers_preserve_direct_environment_imports() -> None:
    graph = import_graph(ROOT)
    for consumer in (
        "tests.test_ci_scheduling",
        "tests.test_server_shared_data",
        "tests.test_microarray_template_cache",
        "tests.test_process_memory",
    ):
        assert "tests.pytester_helpers" in graph.import_edges[consumer]
        assert "tests.test_ci_scheduling" not in graph.import_edges[consumer]
    assert graph.reaches("tests.pytester_helpers", imports_only=True) == {
        "tests",
        "tests.pytester_helpers",
    }


def test_dependency_fanout_reports_per_module_selection(tmp_path: Path) -> None:
    files = {
        "src/wgsextract_cli/__init__.py": "",
        "src/wgsextract_cli/used.py": "",
        "src/wgsextract_cli/unused.py": "",
        "tests/test_client.py": "import wgsextract_cli.used",
        "tests/test_independent.py": "",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    output = report(tmp_path, top=5)
    assert "Test fan-out: median 1; p90 1" in output
    assert "Selection floor: 0 files" in output
    assert "wgsextract_cli.used\t1\t2" in output
    assert "wgsextract_cli.unused\t0\t2" in output


def test_explain_selection_prints_edge_path_and_non_selection(tmp_path: Path) -> None:
    files = {
        "src/wgsextract_cli/__init__.py": "",
        "src/wgsextract_cli/leaf.py": "",
        "src/wgsextract_cli/mid.py": "import wgsextract_cli.leaf\n",
        "tests/test_client.py": "import wgsextract_cli.mid\n",
        "tests/test_independent.py": "",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    explained = ci_select_tests.explain_selection(
        "src/wgsextract_cli/leaf.py", "tests/test_client.py", repository=tmp_path
    )
    assert explained == (
        "import path: tests.test_client -> wgsextract_cli.mid -> wgsextract_cli.leaf"
    )
    not_selected = ci_select_tests.explain_selection(
        "src/wgsextract_cli/leaf.py", "tests/test_independent.py", repository=tmp_path
    )
    assert not_selected.startswith("not selected:")


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/core/report_documents.py",
        "scripts/gen_report_schema.py",
        "src/wgsextract_cli/core/personal_report/overview.py",
        "src/wgsextract_cli/core/gene_lists.py",
        "src/wgsextract_cli/assets/schemas/wgsextract.report.1.schema.json",
    ],
)
def test_929_report_contract_inputs_select_committed_freshness(path: str) -> None:
    selected = select_tests([path])
    assert selected == "all" or "tests/test_report_documents.py" in selected


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/core/results.py",
        "src/wgsextract_cli/core/result_schema.py",
        "scripts/gen_output_schemas.py",
        "src/wgsextract_cli/assets/schemas/wgsextract.result.1.schema.json",
    ],
)
def test_929_result_contract_changes_select_freshness(path: str) -> None:
    selected = select_tests([path])
    assert selected == "all" or "tests/test_result_documents.py" in selected


@pytest.mark.parametrize(
    "path",
    [
        "scripts/server_transport_typescript.py",
        "scripts/gen_server_openapi.py",
        "gui/app/shared/generated/result-records.ts",
        "gui/app/shared/generated/report-records.ts",
    ],
)
def test_989_transport_changes_select_committed_contract_freshness(path: str) -> None:
    assert "tests/test_server_contracts.py" in select_tests([path])


@pytest.mark.parametrize(
    ("path", "expected", "unrelated"),
    [
        (
            "tests/server_helpers.py",
            {
                "tests/test_server_queries.py",
                "tests/test_lookup_inputs.py",
                "tests/test_result_card.py",
            },
            "tests/test_server_paths_schema.py",
        ),
        (
            "tests/server_data.py",
            {
                "tests/test_server_fastq.py",
            },
            "tests/test_server_queries.py",
        ),
        (
            "tests/server_path_cases.py",
            {"tests/test_server_paths.py", "tests/test_server_paths_schema.py"},
            "tests/test_server_queries.py",
        ),
    ],
)
def test_1537_split_server_helpers_select_their_consumers(
    path: str, expected: set[str], unrelated: str
) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert expected <= set(selected)
    assert unrelated not in selected


@pytest.mark.parametrize(
    ("path", "builds_launcher"),
    [
        ("daemon/cmd/wgsextractd/main.go", False),
        ("daemon/internal/server/artifact_save.go", False),
        ("daemon/internal/runner/testdata/python_tool/main.go", True),
        ("daemon/internal/winjob/job_windows.go", True),
        ("daemon/go.mod", True),
        ("daemon/go.sum", True),
    ],
)
def test_2606_daemon_changes_select_server_and_launcher_consumers(
    path: str, builds_launcher: bool
) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert "tests/test_table_writer.py" not in selected
    assert "tests/test_serve_go_engine.py" in selected
    assert "tests/test_server_queries.py" in selected
    assert "tests/test_policy_core.py" in selected
    assert "tests/test_policy_scatter.py" in selected
    assert ("tests/test_fake_tool_launchers.py" in selected) == builds_launcher
    assert ("tests/test_tool_resolution.py" in selected) == builds_launcher

    consumers = ci_select_tests.selection_context(ROOT).direct_closures
    for test, modules in consumers.items():
        if "tests.server_preflight_helpers" in modules or (
            builds_launcher and "tests.native_python_launcher" in modules
        ):
            assert test in selected


@pytest.mark.parametrize(
    ("fake", "consumers", "unrelated"),
    [
        ("deepvariant", {"test_deepvariant.py"}, "test_vcf_callers.py"),
        ("pixi", {"test_pixi_env_probe.py"}, "test_parabricks.py"),
        ("gvcf", {"test_clair3.py", "test_vcf_callers.py"}, "test_deepvariant.py"),
    ],
)
def test_1709_split_fakes_select_their_consumers(
    fake: str, consumers: set[str], unrelated: str
) -> None:
    selected = select_tests([f"tests/fakes/{fake}.py"])
    assert selected != "all"
    assert {f"tests/{name}" for name in consumers} <= set(selected)
    assert f"tests/{unrelated}" not in selected


def test_1537_server_openapi_changes_select_contracts() -> None:
    selected = select_tests(["src/wgsextract_cli/server/openapi.py"])
    assert selected == "all" or {"tests/test_server_contracts.py"} <= set(selected)


@pytest.mark.parametrize("path", ["tests/test_server_fastq.py"])
def test_1537_shared_server_data_still_uses_the_serial_worker(path: str) -> None:
    assert shared_fake_data(ROOT / path)


def test_1709_split_fakes_select_nested_suffix_tests(tmp_path: Path) -> None:
    fake = "tests/fakes/docker.py"
    consumers = ["tests/nested/test_gpu.py", "tests/nested/workflow_test.py"]
    docs_checks = {
        "tests/test_ci_changes.py",
        "tests/test_ci_landing.py",
        "tests/test_ci_required.py",
    }
    root = repository(
        tmp_path,
        {
            fake: "",
            **dict.fromkeys(consumers, "from tests.fakes import docker"),
            **dict.fromkeys(docs_checks, ""),
            "tests/nested/test_unrelated.py": "import json",
        },
    )
    assert select_tests([fake], repository=root) == sorted([*consumers, *docs_checks])
    for test in consumers:
        assert docs_checks <= set(docs_test_targets([test], repository=root))


def test_ready_fast_fallback_keeps_affected_nightly_tests_and_safety_tests(
    tmp_path: Path,
) -> None:
    changed = "src/wgsextract_cli/core/changed.py"
    nightly = "tests/test_contig_calling.py"
    unaffected = "tests/test_realign_resume.py"
    security = "tests/test_server_paths.py"
    recent_failure = "tests/test_result_manifest.py"
    root = repository(
        tmp_path,
        {
            changed: "VALUE = 1",
            nightly: "from wgsextract_cli.core.changed import VALUE",
            unaffected: "import json",
            security: "import json",
            recent_failure: "import json",
        },
    )
    assert ready_test_selection(
        ["pixi.lock", changed], "all", repository=root
    ) == sorted([nightly, security, recent_failure])
    assert ready_test_selection([unaffected], [unaffected], repository=root) == [
        unaffected
    ]


def test_914_single_module_selects_transitive_and_relative_imports(
    tmp_path: Path,
) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/core/changed.py": "VALUE = 1",
            "src/wgsextract_cli/core/reader.py": "from . import changed",
            "tests/test_reader.py": "from wgsextract_cli.core import reader",
            "tests/test_unrelated.py": "import json",
        },
    )
    assert select_tests(["src/wgsextract_cli/core/changed.py"], repository=root) == [
        "tests/test_reader.py"
    ]


def test_1330_harness_keeps_only_real_cli_dependencies(tmp_path: Path) -> None:
    # Use the real harness but isolate it from unrelated core-to-API edges.
    # Otherwise those real dependencies would mask either false edge returning.
    harness = {
        path: (ROOT / path).read_text(encoding="utf-8")
        for path in (
            "scripts/ci_select_tests.py",
            "scripts/ci_test_tiers.py",
            "tests/cli_helpers.py",
            "tests/conftest.py",
            "tests/home_isolation.py",
            "tests/smoke_utils.py",
        )
    }
    leaf = "src/wgsextract_cli/commands/leaf.py"
    root = repository(
        tmp_path,
        {
            **harness,
            "src/wgsextract_cli/main.py": "from wgsextract_cli.commands import leaf",
            leaf: "",
            "tests/test_cli.py": "from tests.cli_helpers import run_cli",
            "tests/test_unrelated.py": "import json",
        },
    )

    graph = import_graph(root)
    dependencies = graph.fixture_dependencies(root / "tests")
    assert "scripts.ci_test_tiers" in dependencies
    assert "scripts.ci_select_tests" not in dependencies
    assert "wgsextract_cli.main" not in dependencies
    assert select_tests([leaf], repository=root) == ["tests/test_cli.py"]


def test_1482_root_fixture_imports_apply_to_regular_tests(tmp_path: Path) -> None:
    module = "src/wgsextract_cli/core/fixture_dependency.py"
    root = repository(
        tmp_path,
        {
            module: "VALUE = 1",
            "conftest.py": "from wgsextract_cli.core.fixture_dependency import VALUE",
            "tests/test_uses_fixture.py": "def test_fixture(): pass",
        },
    )
    assert select_tests([module], repository=root) == ["tests/test_uses_fixture.py"]


@pytest.mark.parametrize(
    "path",
    [
        "tests/conftest.py",
        "tests/deleted_helper.py",
        "tests/fixtures/sample.bam",
        "pyproject.toml",
        "pixi.toml",
        "pixi.lock",
        "unknown/config",
    ],
)
def test_914_shared_inputs_fail_open(path: str) -> None:
    assert select_tests([path]) == "all"


def test_914_workflow_only_selects_ci_tests_and_only_changed_os_smoke() -> None:
    paths = [".github/workflows/macos_ci.yml"]
    selection = select_tests(paths)
    # The retired-command scan reads workflow files, so workflow edits run it too.
    assert selection == sorted(
        {
            *ci_policy_tests(),
            "tests/test_command_renames.py",
            *repository_guard_targets(paths),
        }
    )
    matrix = os_selection(paths, selection, cli=False)
    assert matrix["macos"]
    assert not any(matrix[os] for os in ("ubuntu", "windows", "arm64"))


def test_914_selector_regressions_do_not_start_the_cli_matrix() -> None:
    paths = ["scripts/ci_select_tests.py", "tests/test_ci_selection.py"]
    assert not routes(paths)["cli"]
    assert ci_policy_tests() <= set(select_tests(paths))
    assert "tests/test_table_writer.py" not in select_tests(paths)


def test_1637_reference_certification_test_edits_stay_in_policy_lane() -> None:
    path = "tests/test_ci_reference_store.py"
    assert not routes([path])["cli"]
    assert path in ci_test_targets([path])


def test_1692_remote_audit_edits_run_the_loopback_tests_in_the_policy_lane() -> None:
    paths = ["scripts/check_remote_resources.py"]
    assert not routes(paths)["cli"]
    assert "tests/test_check_remote_resources.py" in ci_test_targets(paths)


def test_1778_maintainer_download_regressions_stay_in_policy_lane() -> None:
    paths = ["tests/test_maintainer_downloads.py"]
    assert not routes(paths)["cli"]
    assert paths[0] in ci_test_targets(paths)


@pytest.mark.parametrize(
    ("helper", "tests"),
    [
        (
            "scripts/maintainer_files.py",
            {
                "tests/test_build_reference_bootstrap.py",
                "tests/test_build_yfull_tree.py",
                "tests/test_maintainer_downloads.py",
                "tests/test_ystr.py",
            },
        ),
        (
            "scripts/maintainer_git.py",
            {"tests/test_build_yfull_tree.py", "tests/test_test_smells.py"},
        ),
    ],
)
def test_1778_shared_helper_edits_run_subprocess_test_consumers(
    helper: str, tests: set[str]
) -> None:
    paths = [helper]
    lanes = os_selection(paths, select_tests(paths), cli=routes(paths)["cli"])
    for platform in ("ubuntu", "windows"):
        selected = lanes[platform]
        assert selected != "all" and tests <= set(selected)
    # Pure-Python maintainer scripts are not Linux ARM64 platform-relevant (#2292).
    assert lanes["arm64"] == []


def test_1339_shadow_regressions_only_run_in_the_ci_policy_lane() -> None:
    paths = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").glob("test_ci_impact_*.py")
    )
    assert paths and not routes(paths)["cli"]
    assert set(paths) <= set(ci_test_targets(paths))


def test_914_lazy_registry_command_selects_its_tests(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/commands/extract.py": "VALUE = 1",
            "src/wgsextract_cli/commands/info.py": "VALUE = 1",
            "src/wgsextract_cli/cli/registration/extract.py": "from wgsextract_cli.cli._lazy import command_handler as handler\n"
            'cmd = handler("wgsextract_cli.commands.extract", "cmd_extract")',
            "tests/test_extract.py": "from wgsextract_cli.cli.registration import extract",
            "tests/test_info.py": "from wgsextract_cli.commands import info",
        },
    )
    assert select_tests(
        ["src/wgsextract_cli/commands/extract.py"], repository=root
    ) == ["tests/test_extract.py"]


def test_914_unresolved_cli_import_selects_all(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/commands/extract.py": "VALUE = 1",
            "src/wgsextract_cli/main.py": "from importlib import import_module\nimport_module(command_name)",
            "tests/test_main.py": "from wgsextract_cli.main import main",
            "tests/test_unrelated.py": "import json",
        },
    )
    assert (
        select_tests(["src/wgsextract_cli/commands/extract.py"], repository=root)
        == "all"
    )


def test_914_finite_startup_registry_reaches_lazy_command(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/commands/extract.py": "VALUE = 1",
            "src/wgsextract_cli/commands/registry.py": (
                "from importlib import import_module\n"
                "class CommandRegistration:\n"
                " def register(self):\n"
                '  import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
                'COMMAND_MODULES = tuple(CommandRegistration(name) for name in ("extract",))'
            ),
            "src/wgsextract_cli/cli/registration/extract.py": (
                "from wgsextract_cli.cli._lazy import command_handler\n"
                'cmd = command_handler("wgsextract_cli.commands.extract", "cmd_extract")'
            ),
            "src/wgsextract_cli/main.py": "from .commands.registry import COMMAND_MODULES",
            "tests/test_main.py": "from wgsextract_cli.main import main",
            "tests/test_other.py": "import json",
        },
    )
    assert select_tests(
        ["src/wgsextract_cli/commands/extract.py"], repository=root
    ) == ["tests/test_main.py"]


def test_2606_api_facade_selects_consumers_of_eager_star_imports(
    tmp_path: Path,
) -> None:
    app = "src/wgsextract_cli/api"
    root = repository(
        tmp_path,
        {
            f"{app}/__init__.py": (
                "from typing import TYPE_CHECKING\nfrom importlib import import_module\n"
                "if TYPE_CHECKING:\n    from ._public import *\n"
                'def __getattr__(name):\n    return getattr(import_module("._public", __package__), name)\n'
            ),
            f"{app}/_public.py": "from ._exports.red import *\nfrom ._exports.blue import *",
            f"{app}/_exports/red.py": "from ..red import Red as Red",
            f"{app}/_exports/blue.py": "from ..blue import Blue as Blue",
            f"{app}/red.py": "class Red: pass",
            f"{app}/blue.py": "raise ImportError('broken eager re-export')",
            "tests/test_red.py": "from wgsextract_cli.api import Red",
            "tests/test_other.py": "import json",
        },
    )
    assert select_tests([f"{app}/blue.py"], repository=root) == ["tests/test_red.py"]


def test_2606_lazy_exports_narrow_imports_and_fail_open_on_escape(
    tmp_path: Path,
) -> None:
    app = "src/wgsextract_cli/api"
    lazy_init = (
        "from importlib import import_module\n"
        "from typing import TYPE_CHECKING, Any\n"
        "if TYPE_CHECKING:\n"
        "    from .blue import Blue\n"
        "_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {\n"
        '    "Red": (".red", "Red"),\n'
        '    "Blue": (".blue", "Blue"),\n'
        "}\n"
        "def __getattr__(name: str) -> Any:\n"
        "    target = _LAZY_EXPORTS.get(name)\n"
        "    if target is not None:\n"
        "        module_name, attr_name = target\n"
        "        module = import_module(module_name, __package__)\n"
        "        return module if attr_name is None else getattr(module, attr_name)\n"
        "    raise AttributeError(name)\n"
    )
    root = repository(
        tmp_path,
        {
            f"{app}/__init__.py": lazy_init,
            f"{app}/red.py": "class Red: pass\n",
            f"{app}/blue.py": "class Blue: pass\n",
            "tests/test_from_red.py": "from wgsextract_cli.api import Red\n",
            "tests/test_bound_red.py": (
                "from wgsextract_cli import api\ndef test_r(): return api.Red\n"
            ),
            "tests/test_escape.py": (
                "from wgsextract_cli import api\n"
                "def test_e(k): return getattr(api, k)\n"
            ),
            "tests/test_star.py": "from wgsextract_cli.api import *\n",
            "tests/test_patch_blue.py": ('TARGET = "wgsextract_cli.api.Blue"\n'),
            "tests/test_unrelated.py": "import json\n",
        },
    )
    assert select_tests([f"{app}/blue.py"], repository=root) == [
        "tests/test_escape.py",
        "tests/test_patch_blue.py",
        "tests/test_star.py",
    ]
    assert select_tests([f"{app}/red.py"], repository=root) == [
        "tests/test_bound_red.py",
        "tests/test_escape.py",
        "tests/test_from_red.py",
        "tests/test_star.py",
    ]


def test_2606_reexported_lazy_package_tracks_consumer_reads(
    tmp_path: Path,
) -> None:
    app = "src/wgsextract_cli/api"
    lazy_init = (
        "from importlib import import_module\n"
        "from typing import Any\n"
        "_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {\n"
        '    "Red": (".red", "Red"),\n'
        '    "Blue": (".blue", "Blue"),\n'
        "}\n"
        "def __getattr__(name: str) -> Any:\n"
        "    target = _LAZY_EXPORTS.get(name)\n"
        "    if target is not None:\n"
        "        module_name, attr_name = target\n"
        "        module = import_module(module_name, __package__)\n"
        "        return module if attr_name is None else getattr(module, attr_name)\n"
        "    raise AttributeError(name)\n"
    )
    root = repository(
        tmp_path,
        {
            f"{app}/__init__.py": lazy_init,
            f"{app}/red.py": "class Red: pass\n",
            f"{app}/blue.py": "class Blue: pass\n",
            "tests/helper.py": "from wgsextract_cli import api\n",
            "tests/helper_chain.py": "from tests.helper import api as reapi\n",
            "tests/helper_red.py": (
                "from wgsextract_cli import api\ndef make_red(): return api.Red\n"
            ),
            "tests/test_reexported_blue.py": (
                "from tests.helper import api\ndef test_b(): assert api.Blue\n"
            ),
            "tests/test_reexported_red.py": (
                "from tests.helper import api\ndef test_r(): assert api.Red\n"
            ),
            "tests/test_chained_blue.py": (
                "from tests.helper_chain import reapi\n"
                "def test_c(): assert reapi.Blue\n"
            ),
            "tests/test_attr_blue.py": (
                "from tests import helper\ndef test_a(): assert helper.api.Blue\n"
            ),
            "tests/test_star_helper.py": (
                "from tests.helper import *\ndef test_s(): assert api.Blue\n"
            ),
            "tests/test_helper_red_only.py": (
                "from tests.helper_red import make_red\n"
                "def test_hr(): return make_red()\n"
            ),
            "tests/test_unrelated.py": "import json\n",
        },
    )
    assert select_tests([f"{app}/blue.py"], repository=root) == [
        "tests/test_attr_blue.py",
        "tests/test_chained_blue.py",
        "tests/test_reexported_blue.py",
        "tests/test_star_helper.py",
    ]
    assert select_tests([f"{app}/red.py"], repository=root) == [
        "tests/test_attr_blue.py",
        "tests/test_helper_red_only.py",
        "tests/test_reexported_red.py",
        "tests/test_star_helper.py",
    ]


def test_2606_mutated_lazy_exports_fails_open(tmp_path: Path) -> None:
    app = "src/wgsextract_cli/api"
    root = repository(
        tmp_path,
        {
            f"{app}/__init__.py": (
                "from importlib import import_module\n"
                '_LAZY_EXPORTS = {"Red": (".red", "Red")}\n'
                '_LAZY_EXPORTS["Blue"] = (".blue", "Blue")\n'
                "def __getattr__(name):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    mod_name, attr = target\n"
                "    return getattr(import_module(mod_name, __package__), attr)\n"
            ),
            f"{app}/red.py": "class Red: pass\n",
            f"{app}/blue.py": "class Blue: pass\n",
            "tests/test_from_red.py": "from wgsextract_cli.api import Red\n",
            "tests/test_unrelated.py": "import json\n",
        },
    )
    assert "wgsextract_cli.api" in import_graph(root).unsafe
    assert select_tests([f"{app}/blue.py"], repository=root) == [
        "tests/test_from_red.py"
    ]


def test_2606_shadowed_type_checking_keeps_body_edges(tmp_path: Path) -> None:
    app = "src/wgsextract_cli"
    root = repository(
        tmp_path,
        {
            f"{app}/a.py": (
                "from typing import TYPE_CHECKING\n"
                "TYPE_CHECKING = True\n"
                "if TYPE_CHECKING:\n"
                "    from . import b\n"
            ),
            f"{app}/b.py": "VALUE = 1\n",
            "tests/test_a.py": "from wgsextract_cli import a\n",
            "tests/test_other.py": "import json\n",
        },
    )
    assert select_tests([f"{app}/b.py"], repository=root) == ["tests/test_a.py"]


@pytest.mark.parametrize(
    "signature",
    [
        "def load(TYPE_CHECKING):",
        "def load(TYPE_CHECKING, /):",
        "def load(*TYPE_CHECKING):",
        "def load(*, TYPE_CHECKING):",
        "def load(**TYPE_CHECKING):",
        "async def load(TYPE_CHECKING):",
    ],
)
def test_2606_parameter_shadowed_type_checking_keeps_body_edges(
    tmp_path: Path, signature: str
) -> None:
    app = "src/wgsextract_cli"
    root = repository(
        tmp_path,
        {
            f"{app}/a.py": (
                "from typing import TYPE_CHECKING\n"
                f"{signature}\n"
                "    if TYPE_CHECKING:\n"
                "        from . import blue\n"
                "        return blue\n"
            ),
            f"{app}/blue.py": "VALUE = 1\n",
            "tests/test_a.py": "from wgsextract_cli import a\n",
            "tests/test_other.py": "import json\n",
        },
    )
    assert select_tests([f"{app}/blue.py"], repository=root) == ["tests/test_a.py"]


@pytest.mark.parametrize(
    "write",
    [
        "import typing\ntyping.TYPE_CHECKING = True\n",
        "import typing as t\nt.TYPE_CHECKING = True\n",
        "import typing\nsetattr(typing, 'TYPE_CHECKING', True)\n",
        "import typing\nmonkeypatch.setattr('typing.TYPE_CHECKING', True)\n",
        "import typing\npatch.object(typing, 'TYPE_CHECKING', True)\n",
        "import typing\nmonkeypatch.setattr(target=typing, name='TYPE_CHECKING', value=True)\n",
        "import typing\npatch.object(target=typing, attribute='TYPE_CHECKING', new=True)\n",
        "import typing\npatch(target='typing.TYPE_CHECKING', new=True)\n",
    ],
)
def test_3155_assigned_type_checking_attribute_keeps_body_edges(
    tmp_path: Path, write: str
) -> None:
    app = "src/wgsextract_cli"
    name = "t" if " as t" in write else "typing"
    root = repository(
        tmp_path,
        {
            f"{app}/leaf.py": "VALUE = 1\n",
            f"{app}/a.py": f"{write}if {name}.TYPE_CHECKING:\n    from . import leaf\n",
            "tests/test_a.py": "from wgsextract_cli import a\n",
            "tests/test_other.py": "import json\n",
        },
    )
    assert select_tests([f"{app}/leaf.py"], repository=root) == ["tests/test_a.py"]


def test_2606_selector_keeps_subprocess_dependencies_for_mutated_argv(
    tmp_path: Path,
) -> None:
    app = "src/wgsextract_cli"
    root = repository(
        tmp_path,
        {
            f"{app}/main.py": "from .cli.parser import build_parser",
            f"{app}/cli/parser.py": "from ..commands.registry import COMMAND_MODULES",
            f"{app}/commands/registry.py": (
                "from importlib import import_module\n"
                "class CommandRegistration:\n"
                " def register(self):\n"
                '  import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
                'COMMAND_MODULES = tuple(CommandRegistration(name) for name in ("red", "blue"))'
            ),
            **{
                f"{app}/cli/registration/{group}.py": (
                    "from wgsextract_cli.cli._lazy import command_handler\n"
                    f'cmd = command_handler("wgsextract_cli.commands.{group}", "run")'
                )
                for group in ("red", "blue")
            },
            f"{app}/commands/red.py": "",
            f"{app}/commands/blue.py": "",
            "tests/test_cli.py": (
                "import subprocess, sys\n"
                'args = [sys.executable, "-m", "wgsextract_cli", "red"]\n'
                'args[-1] = "blue"\n'
                "subprocess.run(args, check=True)\n"
            ),
            "tests/test_other.py": "import json",
        },
    )
    assert select_tests([f"{app}/commands/blue.py"], repository=root) == [
        "tests/test_cli.py"
    ]


def test_914_dynamic_relative_import_uses_explicit_package(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/core/changed.py": "VALUE = 1",
            "src/wgsextract_cli/commands/reader.py": (
                "from importlib import import_module as load\n"
                'load(".changed", "wgsextract_cli.core")'
            ),
            "tests/test_reader.py": "from wgsextract_cli.commands import reader",
            "tests/test_other.py": "import json",
        },
    )
    assert select_tests(["src/wgsextract_cli/core/changed.py"], repository=root) == [
        "tests/test_reader.py"
    ]


def test_914_literal_file_input_selects_reader(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "reference/input.csv": "value",
            "tests/test_reader.py": 'from pathlib import Path\nPath("reference/input.csv").read_text()',
            "tests/test_other.py": "import json",
        },
    )
    assert select_tests(["reference/input.csv"], repository=root) == [
        "tests/test_reader.py"
    ]


def test_914_conftest_source_dependency_selects_fixture_users(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/core/config.py": "VALUE = 1",
            "src/wgsextract_cli/commands/extract.py": "VALUE = 1",
            "tests/conftest.py": "from tests.helpers import isolate",
            "tests/helpers.py": (
                "def isolate():\n from wgsextract_cli.core import config\n"
                "def unused():\n from wgsextract_cli.commands import extract\n"
            ),
            "tests/test_isolation.py": "import json",
        },
    )
    assert select_tests(["src/wgsextract_cli/core/config.py"], repository=root) == [
        "tests/test_isolation.py"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/api/_specs/ref.py",
        "src/wgsextract_cli/api/_specs/_ref_library.py",
    ],
)
def test_2836_reference_specs_select_reference_commands_and_pickle_guard(
    path: str,
) -> None:
    assert (ROOT / path).is_file()
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert {
        "tests/test_ref_commands.py",
        "tests/test_offline_download_sizes.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    } <= set(selected)


def test_914_assets_do_not_hide_indirect_runtime_consumers() -> None:
    # Mapped assets narrow from 'all' while keeping indirect runtime consumers (#2292).
    selected = select_tests(["src/wgsextract_cli/assets/reference/seed_genomes.csv"])
    assert isinstance(selected, list)
    assert "tests/test_ref_commands.py" in selected
    assert "tests/test_report_issue.py" in selected


def test_914_sibling_helper_file_inputs_propagate_to_importers(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "gui/mockups/serve.py": "",
            "tests/test_reader.py": 'from pathlib import Path\nSCRIPT = Path("gui/mockups/serve.py")',
            "tests/test_importer.py": "from test_reader import SCRIPT",
            "tests/test_unrelated.py": "import json",
        },
    )
    assert select_tests(["gui/mockups/serve.py"], repository=root) == [
        "tests/test_importer.py",
        "tests/test_reader.py",
    ]


def test_914_real_lazy_command_and_startup_tests_are_selected() -> None:
    selected = select_tests(["src/wgsextract_cli/commands/reads/extract.py"])
    assert selected != "all"
    assert "tests/test_extract_commands.py" in selected
    assert "tests/test_cli_parser.py" in selected


def test_1872_import_layers_run_for_combined_resource_and_specs_changes(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    def commit(*paths: str) -> None:
        git("add", "--", *paths)
        subprocess.run(
            [*_FAST_GIT_COMMIT, "selection fixture"], cwd=tmp_path, check=True
        )

    git("init", "--quiet")
    guards = {"tests/test_import_layers.py", "tests/test_text_newlines.py"}
    repository(tmp_path, dict.fromkeys(guards, "def test_guard(): pass\n"))
    commit(*guards)
    base = git("rev-parse", "HEAD")

    # Representative paths from #1813 (resource split) and #1814 (API specs).
    # Keep the fixture paths distinct from literal reads of the real worktree.
    package = "/".join(("src", "wgsextract_cli"))
    changes = (
        (
            "commands/_microarray_outputs.py",
            "core/_resource_alignment.py",
        ),
        (
            "api/_specs/microarray.py",
            "cli/registration/microarray.py",
            "server/_layer_probe.py",
            "main.py",
        ),
    )
    for relative_paths in changes:
        paths = [f"{package}/{path}" for path in relative_paths]
        repository(tmp_path, dict.fromkeys(paths, "pass\n"))
        commit(*paths)
    for relative_paths in changes:
        for path in relative_paths:
            assert select_tests([f"{package}/{path}"], repository=tmp_path) == sorted(
                guards
            )

    output = dict(
        line.split("=", 1)
        for line in _run_router_in_process(tmp_path, base, "--queue").splitlines()
    )
    assert guards <= set(json.loads(output["queue_tests"]))
    assert json.loads(output["ubuntu_tests"]) == []
    assert json.loads(output["windows_tests"]) == []


def test_1496_split_help_catalog_selects_help_contract_tests() -> None:
    paths = ["src/wgsextract_cli/commands/_help_catalog/vcf.py"]
    selected = select_tests(paths)
    assert selected != "all"
    assert {
        "tests/test_cli_help.py",
        "tests/test_command_needs.py",
        "tests/test_regen.py",
    }.issubset(selected)
    assert "tests/test_cli_help.py" in docs_test_targets(paths)


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/cli/registration/consensus.py",
        "src/wgsextract_cli/core/command_messages/microarray.py",
        "src/wgsextract_cli/api/_specs/cohort.py",
    ],
)
def test_1906_help_changes_run_budget_guard_on_merged_tree(path: str) -> None:
    assert (
        "tests/test_cli_help.py::test_help_stays_token_efficient"
        in queue_test_targets([path])
    )


def test_desktop_output_defaults_guard_is_selected_for_a_gui_source_edit() -> None:
    path = "gui/next/src/guided/Convert.svelte"
    assert "tests/test_desktop_output_defaults.py" in select_tests([path])
    assert "tests/test_desktop_output_defaults.py" in queue_test_targets([path])


def test_914_real_leaf_module_does_not_select_unrelated_ci_tests() -> None:
    paths = ["src/wgsextract_cli/commands/dev/benchmark/chip.py"]
    selected = select_tests(paths)
    assert "tests/test_microarray_chip_benchmark.py" in selected
    assert "tests/test_ci_ledger.py" not in selected
    assert "tests/test_clean_outputs.py" not in selected
    assert len(set(selected).difference(repository_guard_targets(paths))) < 19


def test_3155_catalogue_formats_do_not_depend_on_chip_benchmark() -> None:
    benchmark = select_tests(["src/wgsextract_cli/commands/dev/benchmark/chip.py"])
    assert "tests/test_microarray_chip_catalogue.py" not in benchmark
    formats = select_tests(["src/wgsextract_cli/core/microarray/formats.py"])
    assert "tests/test_microarray_chip_catalogue.py" in formats
    assert "tests/test_microarray_chip_benchmark.py" in formats


def test_914_empty_selection_skips_without_starting_pixi() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_run_tests.py"),
            "--selection",
            json.dumps([]),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_env_without_pythonpath(),
    )
    assert result.returncode == 0
    assert "skipping" in result.stdout


def test_914_transitive_docs_reader_has_an_executable_lane() -> None:
    paths = ["scripts/build_mockup_previews.py"]
    assert "tests/test_mockup_review_edges.py" in select_tests(paths)
    assert routes(paths)["cli"]


@pytest.mark.parametrize("path", ["scripts/longrun.py", "scripts/longrun_guards.py"])
def test_1636_longrun_only_change_selects_its_subprocess_tests(path: str) -> None:
    paths = [path]
    selected = select_tests(paths)
    assert selected != "all"
    assert "tests/test_longrun.py" in selected
    assert routes(paths)["cli"]


def test_914_mixed_product_and_generated_docs_cannot_skip_freshness() -> None:
    selected = select_tests(["tests/test_table_writer.py", "site_src/api.md"])
    assert "tests/test_table_writer.py" in selected
    assert "tests/test_site_references.py" in selected


def test_1132_config_guide_changes_run_generated_reference_freshness() -> None:
    paths = ["docs/data/configuration-guide.md"]
    assert routes(paths)["docs"]
    assert not routes(paths)["cli"]
    expected = ["tests/test_site_references.py", *repository_guard_targets(paths)]
    assert docs_test_targets(paths) == expected
    assert select_tests(paths) == sorted(expected)


def test_2615_resource_licence_register_change_runs_enforcer() -> None:
    paths = ["docs/standards/resource-licences.md"]
    assert routes(paths)["docs"]
    assert not routes(paths)["cli"]
    expected = ["tests/test_resource_licences.py", *repository_guard_targets(paths)]
    assert docs_test_targets(paths) == expected
    assert select_tests(paths) == sorted(expected)


def test_914_ci_observer_change_keeps_its_actual_readers() -> None:
    paths = ["scripts/ci_failures.py"]
    selected = ci_test_targets(paths)
    assert "tests/test_ci_failures.py" in selected
    assert "tests/test_ci_main_observer.py" in selected
    assert set(select_tests(paths)) <= set(selected)
    assert not routes(paths)["cli"]


def test_2860_readme_only_change_selects_docs_command_guard() -> None:
    paths = ["README.md"]
    guard = "tests/test_docs_commands.py"
    assert guard in docs_test_targets(paths)
    assert guard in select_tests(paths)
    assert guard in queue_test_targets(paths)


def test_914_prose_policy_files_do_not_start_ci_tests() -> None:
    paths = [".github/copilot-instructions.md", ".github/README.md"]
    assert select_tests(paths) == repository_guard_targets(paths)
    assert ci_test_targets(paths) == []
    assert {area for area, enabled in routes(paths).items() if enabled} == {"docs"}


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/assets/reference/poz/t2t.bed",
        "src/wgsextract_cli/ydna/y_str/data.tsv",
    ],
)
def test_914_packaged_resources_cannot_hide_runtime_consumers(path: str) -> None:
    assert select_tests([path]) == "all"


def test_914_collection_errors_are_reported_in_replay() -> None:
    observed = failed_test_files(
        "ERROR tests/test_missing_dependency.py - ImportError: no package\n"
        "FAILED tests/test_runtime.py::test_error - AssertionError\n"
        "ERROR tests/test_no_suffix.py"
    )
    assert observed == {
        "tests/test_missing_dependency.py",
        "tests/test_runtime.py",
        "tests/test_no_suffix.py",
    }


def test_914_explicit_e2e_paths_keep_the_dedicated_runner() -> None:
    returncode, stdout = _run_ci_run_tests_in_process(["tests/test_e2e_full_genome.py"])
    assert returncode == 0
    assert "skipping" in stdout


def test_914_shared_workflow_change_exercises_all_os_smokes() -> None:
    paths = [".github/workflows/os_tests.yml"]
    matrix = os_selection(paths, select_tests(paths), cli=False)
    assert all(matrix.values())
    assert not routes(paths)["cli"]


def test_923_local_selector_cli_prints_only_diff_selection(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    git("init", "--quiet")
    (tmp_path / "README.md").write_bytes(b"initial")
    repository(tmp_path, {"tests/test_unrelated.py": "def test_unrelated(): pass\n"})
    git("add", ".")
    subprocess.run([*_FAST_GIT_COMMIT, "base"], cwd=tmp_path, check=True)
    base = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_bytes(b"changed")
    git("add", ".")
    subprocess.run([*_FAST_GIT_COMMIT, "prose"], cwd=tmp_path, check=True)
    script = stage_router(tmp_path)
    standalone = subprocess.check_output(
        [
            sys.executable,
            str(script),
            "--base",
            base,
            "--head",
            "HEAD",
            "--print-tests",
        ],
        cwd=tmp_path,
        text=True,
        encoding="utf-8",
        env=_env_without_pythonpath(),
    )
    assert json.loads(standalone) == []
    assert (
        json.loads(_run_router_in_process(tmp_path, base, "--print-tests", "--ready"))
        == []
    )


@pytest.mark.parametrize(
    ("path", "readers"),
    [
        (
            "src/wgsextract_cli/assets/schemas/wgsextract.result.1.schema.json",
            {
                "tests/test_output_contracts.py",
                "tests/test_result_documents.py",
                # Callers of results.load_schema() validate documents with it.
                "tests/test_api.py",
                "tests/test_artifact_lineage.py",
            },
        ),
        (
            "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json",
            {
                "tests/test_server_contracts.py",
                "tests/test_regen.py",
            },
        ),
        (
            "src/wgsextract_cli/assets/schemas/wgsextract.paraphase.1.schema.json",
            # Reads the package-relative resource path.
            {"tests/test_typing_paraphase.py"},
        ),
        (
            "src/wgsextract_cli/assets/schemas/wgsextract.report.1.schema.json",
            {"tests/test_report_documents.py", "tests/test_personal_report.py"},
        ),
    ],
)
def test_2292_schema_json_selects_its_readers_not_the_suite(
    path: str, readers: set[str]
) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert readers <= set(selected)
    assert "tests/test_table_writer.py" not in selected
    assert routes([path])["cli"]


def test_2292_schema_readers_include_loader_callers_and_generators(
    tmp_path: Path,
) -> None:
    schema = "src/wgsextract_cli/assets/schemas/wgsextract.thing.1.schema.json"
    root = repository(
        tmp_path,
        {
            schema: "{}",
            "src/wgsextract_cli/core/things.py": "def load_schema(): pass",
            "scripts/gen_output_schemas.py": "",
            "tests/test_validates.py": (
                "from wgsextract_cli.core import things\nthings.load_schema()"
            ),
            "tests/schema_helpers.py": (
                "from wgsextract_cli.core.things import load_schema\n"
                "VALIDATOR = load_schema()"
            ),
            "tests/test_helper_user.py": "from tests.schema_helpers import VALIDATOR",
            "tests/test_names_file.py": 'NAME = "wgsextract.thing.1.schema.json"',
            "tests/test_freshness.py": "from scripts import gen_output_schemas",
            "tests/test_imports_only.py": "from wgsextract_cli.core import things",
        },
    )
    assert select_tests([schema], repository=root) == [
        "tests/test_freshness.py",
        "tests/test_helper_user.py",
        "tests/test_names_file.py",
        "tests/test_validates.py",
    ]


@pytest.mark.parametrize(
    ("parts", "expect_ci_selection_absent"),
    [
        (("src", "wgsextract_cli", "commands", "dev", "benchmark", "chip.py"), True),
        (("src", "wgsextract_cli", "main.py"), False),
        (("scripts", "output_contracts.py"), True),
        (("scripts", "regen.py"), True),
    ],
)
def test_2292_load_schema_guard_selected_for_scanned_python_paths(
    parts: tuple[str, ...], expect_ci_selection_absent: bool
) -> None:
    # Keep the test path distinct from literal reads of the real worktree.
    path = "/".join(parts)
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert "tests/test_load_schema_guard.py" in selected
    if expect_ci_selection_absent:
        assert "tests/test_ci_selection.py" not in selected
    if path.startswith("src/"):
        assert "tests/test_load_schema_guard.py" in queue_test_targets([path])


@pytest.mark.parametrize(
    ("path", "readers"),
    [
        ("gui/tests/wgsextract/test_bundle_cli_args.py", set()),
        ("gui/tools/tasks.py", {"tests/test_bump_version.py"}),
        (
            "gui/examples/WGSExtract/scripts/viewer_region.py",
            {
                "tests/test_gui_viewer_reference.py",
                "tests/test_ref_bootstrap_config.py",
            },
        ),
    ],
)
def test_2292_gui_python_selects_root_readers_of_its_area(
    path: str, readers: set[str]
) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert readers <= set(selected)
    product = set(selected).difference(repository_guard_targets([path]))
    assert routes([path])["cli"] == bool(product)


def test_2292_gui_neighbour_module_selects_readers_of_its_loader(
    tmp_path: Path,
) -> None:
    root = repository(
        tmp_path,
        {
            "gui/tools/tasks.py": "from precheck import check",
            "gui/tools/precheck.py": "def check(): pass",
            "gui/other/tool.py": "",
            "tests/test_tasks.py": 'TASKS = "gui/tools/tasks.py"',
            "tests/test_other.py": 'TOOL = "gui/other/tool.py"',
        },
    )
    assert select_tests(["gui/tools/precheck.py"], repository=root) == [
        "tests/test_tasks.py"
    ]
    assert select_tests(["gui/tools/new.py"], repository=root) == [
        "tests/test_tasks.py"
    ]


@pytest.mark.parametrize(
    ("path", "readers"),
    [
        (".git-blame-ignore-revs", []),
        (
            "justfile",
            [
                "tests/test_bump_version.py",
                "tests/test_command_renames.py",
                "tests/test_regen.py",
            ],
        ),
    ],
)
def test_2292_root_tool_config_selects_only_its_readers(
    path: str, readers: list[str]
) -> None:
    expected = sorted(set(readers).union(repository_guard_targets([path])))
    assert select_tests([path]) == expected
    assert routes([path])["cli"] == bool(readers)


@pytest.mark.parametrize("declaration", ["", "CI_POLICY = True\n"])
def test_2393_pre_commit_config_selects_agent_text_test(
    tmp_path: Path, declaration: str
) -> None:
    present = repository(
        tmp_path / "with-test",
        {
            ".pre-commit-config.yaml": "repos: []\n",
            "scripts/agent_root.py": (
                "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
            ),
            "tests/test_check_agent_text.py": (
                "from scripts.agent_root import ROOT\n"
                'CONFIG = ROOT / ".pre-commit-config.yaml"\n' + declaration
            ),
            "tests/test_unrelated.py": "import json\n",
        },
    )
    paths = [".pre-commit-config.yaml"]
    assert ci_path(paths[0], repository=present)
    assert ci_test_targets(paths, repository=present) == [
        "tests/test_check_agent_text.py"
    ]
    assert routes(paths, repository=present)["cli"] is False

    absent = repository(
        tmp_path / "without-test",
        {
            ".pre-commit-config.yaml": "repos: []\n",
            "tests/test_unrelated.py": "import json\n",
        },
    )
    assert select_tests([".pre-commit-config.yaml"], repository=absent) == []
    assert routes([".pre-commit-config.yaml"], repository=absent)["cli"] is False


@pytest.mark.parametrize(
    ("path", "consumers", "unrelated"),
    [
        (
            "tests/disk_volumes.py",
            {"tests/test_temp_directory.py", "tests/test_realign.py"},
            "tests/test_table_writer.py",
        ),
        (
            "tests/http_server.py",
            {"tests/test_segmented_download.py", "tests/test_cancellable_http.py"},
            "tests/test_table_writer.py",
        ),
        (
            "tests/e2e_base.py",
            {"tests/test_e2e_helpers.py", "tests/test_e2e_fast_chrM.py"},
            "tests/test_table_writer.py",
        ),
        (
            "tests/ci_routing_helpers.py",
            {"tests/test_ci_selection.py", "tests/test_ci_changes.py"},
            "tests/test_table_writer.py",
        ),
        # Some tests import it by bare name through pytest's tests/ pythonpath.
        (
            "tests/smoke_utils.py",
            {"tests/test_e2e_helpers.py"},
            "tests/test_ci_capacity.py",
        ),
        (
            "tests/online_only_helpers.py",
            {"tests/test_child_online_only_approvals.py"},
            "tests/test_ci_capacity.py",
        ),
        (
            "tests/cli_helpers.py",
            {"tests/test_gtex.py"},
            "tests/test_ci_capacity.py",
        ),
    ],
)
def test_2292_shared_test_modules_select_their_importers(
    path: str, consumers: set[str], unrelated: str
) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert consumers <= set(selected)
    assert unrelated not in selected


def test_2292_bare_helper_import_selects_its_importer(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        {
            "tests/shared.py": "VALUE = 1",
            "tests/test_bare.py": "from shared import VALUE",
            "tests/test_qualified.py": "from tests.shared import VALUE",
            "tests/test_unrelated.py": "import json",
        },
    )
    assert select_tests(["tests/shared.py"], repository=root) == [
        "tests/test_bare.py",
        "tests/test_qualified.py",
    ]
    assert select_tests(["tests/removed.py"], repository=root) == "all"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("pyproject.toml", True),
        ("scripts/build_package_artifacts.py", True),
        ("scripts/gen_server_openapi.py", True),
        ("scripts/package_smoke.py", True),
        ("scripts/json_lines.py", True),
        ("src/wgsextract_cli/server/reference_probe.py", True),
        ("src/wgsextract_cli/core/bwa_mem2.py", True),
        ("src/wgsextract_cli/cli/help_index.py", True),
        ("src/wgsextract_cli/main.py", True),
        ("docs/ci_routing.md", False),
        ("AGENTS.md", False),
        ("gui/app/shared/config.ts", False),
        ("native/bwa/bwa.c", False),
        ("tests/test_table_writer.py", False),
        ("scripts/ci_changes.py", False),
        ("src/wgsextract_cli/core/clair3_onnx_worker.py", False),
    ],
)
def test_2397_package_smoke_routes_build_config_hooks_and_reached_modules(
    path: str, expected: bool
) -> None:
    assert package_smoke_required([path]) is expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            (
                "pyproject.toml",
                '[build-system]\nrequires = ["hatchling", "platformdirs"]\n',
            ),
            True,
        ),
        (
            (
                "src/wgsextract_cli/server/reference_probe.py",
                "import unlisted_build_dep\n\ndef probe() -> None:\n    pass\n",
            ),
            True,
        ),
        (
            (
                "src/wgsextract_cli/main.py",
                "import unlisted_runtime_dep\nfrom . import entry_helper\n\ndef main() -> None:\n    entry_helper.boot()\n",
            ),
            True,
        ),
        (
            (
                "src/wgsextract_cli/entry_helper.py",
                "import unlisted_runtime_dep\n\ndef boot() -> None:\n    pass\n",
            ),
            True,
        ),
        (("docs/guide.md", "updated docs\n"), False),
        (("src/wgsextract_cli/isolated_worker.py", "VALUE = 2\n"), False),
    ],
)
def test_2397_router_cli_routes_package_smoke_from_git_diff(
    tmp_path: Path,
    _package_smoke_git_template: tuple[Path, str],
    change: tuple[str, str],
    expected: bool,
) -> None:
    template_repo, base = _package_smoke_git_template
    shutil.copytree(template_repo, tmp_path, dirs_exist_ok=True)

    changed_path, content = change
    target = tmp_path / changed_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "add", changed_path],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run([*_FAST_GIT_COMMIT, "change"], cwd=tmp_path, check=True)

    ready_output = dict(
        line.split("=", 1)
        for line in _run_router_in_process(tmp_path, base, "--ready").splitlines()
    )
    assert ready_output["package_smoke"] == str(expected).lower()

    queue_output = dict(
        line.split("=", 1)
        for line in _run_router_in_process(tmp_path, base, "--queue").splitlines()
    )
    assert queue_output["package_smoke"] == str(expected).lower()


@pytest.mark.parametrize(
    ("deleted_paths", "expected"),
    [
        (["src/wgsextract_cli/server/deleted_module.py"], True),
        (["scripts/json_lines.py"], True),
        (["scripts/json_lines.py", "scripts/json_lines_v2.py"], True),
        (["tests/deleted_test.py"], False),
    ],
)
def test_2397_deleted_package_or_script_module_fails_open_to_package_smoke(
    tmp_path: Path, deleted_paths: list[str], expected: bool
) -> None:
    root = repository(
        tmp_path,
        {
            "scripts/gen_server_openapi.py": (
                "from scripts.json_lines import dump_json\n"
                "from wgsextract_cli.server import http_api\n"
            ),
            "scripts/json_lines_v2.py": "def dump_json() -> None:\n    pass\n",
            "src/wgsextract_cli/__init__.py": "",
            "src/wgsextract_cli/server/__init__.py": "",
            "src/wgsextract_cli/server/http_api.py": "X = 1\n",
        },
    )
    assert package_smoke_required(deleted_paths, repository=root) is expected


def test_2397_pr_ci_wires_package_smoke_into_ready_gate_and_required() -> None:
    workflow = (ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    assert "package_smoke: ${{ steps.diff.outputs.package_smoke }}" in workflow
    job = workflow.split("\n  package-smoke:\n", 1)[1].split("\n  pages:\n", 1)[0]
    assert "github.event.pull_request.draft != true" in job
    assert "needs.changes.outputs.package_smoke == 'true'" in job
    assert "event_name == 'pull_request'" not in job
    assert "event_name != 'merge_group'" not in job
    assert "pixi run -e dev --no-install package-smoke" in job
    for gate in ("ready-gate", "required"):
        block = workflow.split(f"\n  {gate}:\n", 1)[1].split("\n  required:\n", 1)[0]
        needs_line = next(
            line for line in block.splitlines() if line.strip().startswith("needs:")
        )
        assert "package-smoke" in needs_line
    assert '"package-smoke": "${{ needs.package-smoke.result }}"' in workflow


def test_2297_docs_target_presence_is_cached_per_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_ci_caches(monkeypatch)
    regen_script = "/".join(("scripts", "regen.py"))
    regen_test = "/".join(("tests", "test_regen.py"))
    with_test = repository(tmp_path / "with", {regen_script: "X = 1\n", regen_test: ""})
    without_test = repository(tmp_path / "without", {regen_script: "X = 1\n"})
    assert docs_test_targets([regen_script], repository=with_test) == [regen_test]
    assert docs_test_targets([regen_script], repository=without_test) == []
    (without_test / regen_test).parent.mkdir()
    (without_test / regen_test).write_text("", encoding="utf-8")
    ci_test_dependencies.present_docs_test_targets.cache_clear()
    assert docs_test_targets([regen_script], repository=without_test) == [regen_test]


def test_2417_declared_test_lists_filter_to_head_modules(tmp_path: Path) -> None:
    # Build synthetic paths dynamically so the input scanner ignores them.
    regen_script = "/".join(("scripts", "regen.py"))
    regen_test = "/".join(("tests", "test_regen.py"))
    newlines_test = "/".join(("tests", "test_text_newlines.py"))
    root = repository(
        tmp_path,
        {
            regen_script: "X = 1\n",
            "scripts/maintainer_files.py": "X = 1\n",
            regen_test: "",
            "tests/test_ci_changes.py": "CI_POLICY = True\n",
            "tests/test_table_writer.py": "",
            "tests/test_contamination.py": "",
            "tests/test_ystr.py": "",
            "tests/test_result_manifest.py": "",
        },
    )
    assert docs_test_targets([regen_script], repository=root) == [regen_test]
    assert documentation_targets(
        [regen_script],
        [regen_test, newlines_test],
        repository=root,
    ) == [regen_test]
    removed_policy = "tests/test_ci_capacity.py"
    assert ci_test_targets([removed_policy], repository=root) == []
    assert ci_test_targets(
        [removed_policy], repository=root, removed_ci_tests=frozenset({removed_policy})
    ) == ["tests/test_ci_changes.py"]
    assert os_selection(
        [".github/workflows/ubuntu_ci.yml", "scripts/ci_certify.py"],
        [],
        cli=False,
        repository=root,
    )["ubuntu"] == ["tests/test_table_writer.py"]
    assert routed_suites(["scripts/ci_changes.py"], [], repository=root) == [
        "tests/test_contamination.py"
    ]
    assert queue_test_targets(["src/wgsextract_cli/a.py"], repository=root) == [
        "tests/test_result_manifest.py",
        "tests/test_table_writer.py",
    ]
    assert select_tests(["scripts/maintainer_files.py"], repository=root) == [
        "tests/test_ystr.py"
    ]


def test_2606_aliased_lazy_exports_table_fails_open(tmp_path: Path) -> None:
    """Aliasing _LAZY_EXPORTS (`exports = _LAZY_EXPORTS`) can mutate targets at runtime
    and must fail open so downstream changes are never missed by test selection."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/pkg/__init__.py": (
                "from importlib import import_module\n"
                "_LAZY_EXPORTS = {'Red': ('.red', 'Red'), 'Blue': ('.blue', 'Blue')}\n"
                "exports = _LAZY_EXPORTS\n"
                "exports['Red'] = ('.blue', 'Blue')\n"
                "def __getattr__(name: str):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is None:\n"
                "        raise AttributeError(name)\n"
                "    module_name, attr = target\n"
                "    mod = import_module(module_name, __package__)\n"
                "    return mod if attr is None else getattr(mod, attr)\n"
            ),
            "src/wgsextract_cli/pkg/red.py": "Red = 1\n",
            "src/wgsextract_cli/pkg/blue.py": "Blue = 2\n",
            "tests/test_red.py": (
                "from wgsextract_cli.pkg import Red\ndef test_red(): assert Red == 2\n"
            ),
        },
    )
    assert select_tests(["src/wgsextract_cli/pkg/blue.py"], repository=root) == [
        "tests/test_red.py"
    ]


def test_2606_rebound_getattr_param_fails_open(tmp_path: Path) -> None:
    """Rebinding the __getattr__ lookup parameter (`name = 'Blue'`) redirects
    imports to another target and must fail open."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/pkg/__init__.py": (
                "from importlib import import_module\n"
                "_LAZY_EXPORTS = {'Red': ('.red', 'Red'), 'Blue': ('.blue', 'Blue')}\n"
                "def __getattr__(name: str):\n"
                "    name = 'Blue'\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is None:\n"
                "        raise AttributeError(name)\n"
                "    module_name, attr = target\n"
                "    mod = import_module(module_name, __package__)\n"
                "    return mod if attr is None else getattr(mod, attr)\n"
            ),
            "src/wgsextract_cli/pkg/red.py": "Red = 1\n",
            "src/wgsextract_cli/pkg/blue.py": "Blue = 2\n",
            "tests/test_red.py": (
                "from wgsextract_cli.pkg import Red\ndef test_red(): assert Red == 2\n"
            ),
        },
    )
    assert select_tests(["src/wgsextract_cli/pkg/blue.py"], repository=root) == [
        "tests/test_red.py"
    ]


def test_2606_wildcard_import_can_overwrite_type_checking_only_when_reachable(
    tmp_path: Path,
) -> None:
    """A reachable wildcard import can shadow TYPE_CHECKING so guarded imports
    must be retained, whereas a wildcard import inside TYPE_CHECKING stays pruned."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/pkg/__init__.py": "",
            "src/wgsextract_cli/pkg/helper.py": "TYPE_CHECKING = True\n",
            "src/wgsextract_cli/pkg/blue.py": "VALUE = 1\n",
            "src/wgsextract_cli/pkg/runtime_star.py": (
                "from typing import TYPE_CHECKING\n"
                "from .helper import *\n"
                "if TYPE_CHECKING:\n"
                "    from .blue import VALUE\n"
            ),
            "src/wgsextract_cli/pkg/type_only_star.py": (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from .helper import *\n"
                "    from .blue import VALUE\n"
            ),
            "tests/test_runtime_star.py": (
                "from wgsextract_cli.pkg import runtime_star\n"
                "def test_ok(): assert runtime_star\n"
            ),
            "tests/test_type_only_star.py": (
                "from wgsextract_cli.pkg import type_only_star\n"
                "def test_ok(): assert type_only_star\n"
            ),
        },
    )
    assert select_tests(["src/wgsextract_cli/pkg/blue.py"], repository=root) == [
        "tests/test_runtime_star.py"
    ]


@pytest.mark.parametrize(
    ("path", "relevant"),
    [
        ("pixi.lock", True),
        ("pyproject.toml", True),
        ("tests/conftest.py", True),
        ("native/bwa/align.c", True),
        ("daemon/cmd/wgsextractd/main.go", True),
        ("packaging/wgse-bwa/recipe.yaml", True),
        ("packaging/windows/pin.py", False),
        ("packaging/windows-arm64/install_candidate.ps1", False),
        ("src/wgsextract_cli/core/windows_arm64.py", False),
        ("src/wgsextract_cli/core/dependencies.py", True),
        ("src/wgsextract_cli/core/managed_binary_catalog.py", True),
        ("src/wgsextract_cli/core/alignment/memory.py", True),
        ("src/wgsextract_cli/api/_platform_support.py", True),
        ("src/wgsextract_cli/commands/reads/align.py", True),
        ("src/wgsextract_cli/commands/alignment/backends.py", True),
        ("src/wgsextract_cli/commands/call/imputation.py", True),
        ("src/wgsextract_cli/commands/call/gatk.py", True),
        ("src/wgsextract_cli/commands/call/freebayes.py", True),
        ("src/wgsextract_cli/commands/call/deepvariant.py", True),
        ("src/wgsextract_cli/core/imputation_panel.py", True),
        ("src/wgsextract_cli/core/parabricks.py", True),
        ("src/wgsextract_cli/server/preflight_callers.py", True),
        ("tests/test_imputation.py", True),
        ("tests/fixtures/imputation_hg002/sample.vcf", True),
        ("tests/test_native_aligners.py", True),
        (".github/workflows/linux_arm64.yml", True),
        (".github/workflows/os_tests.yml", True),
        ("src/wgsextract_cli/core/microarray/formats.py", False),
        ("src/wgsextract_cli/core/ref_library/catalog.py", False),
        ("src/wgsextract_cli/assets/reference/seed_genomes.csv", False),
        ("tests/test_table_writer.py", False),
        ("native/README.md", False),
    ],
)
def test_2292_arm64_pr_lane_routes_only_platform_relevant_changes(
    path: str, relevant: bool
) -> None:
    assert arm64_platform_relevant([path]) is relevant
    lanes = os_selection([path], ["tests/test_table_writer.py"], cli=True)
    for platform in ("ubuntu", "windows"):
        assert lanes[platform] == ["tests/test_table_writer.py"]
    assert lanes["arm64"] == (["tests/test_table_writer.py"] if relevant else [])


def test_2292_arm64_retains_broad_fallback_and_imputation_selections() -> None:
    ordinary = ["src/wgsextract_cli/core/microarray/formats.py"]
    assert os_selection(ordinary, "all", cli=True)["arm64"] == "all"
    assert os_selection(
        ordinary, ["tests/test_table_writer.py"], cli=True, arm64_required=True
    )["arm64"] == ["tests/test_table_writer.py"]
    assert os_selection(ordinary, ["tests/test_imputation.py"], cli=True)["arm64"] == [
        "tests/test_imputation.py"
    ]


def test_2292_arm64_keeps_remote_certification_test_even_when_cli_not_platform_relevant() -> (
    None
):
    paths = ["scripts/ci_certify_ssh.py", "tests/test_table_writer.py"]
    lanes = os_selection(paths, ["tests/test_table_writer.py"], cli=True)
    assert lanes["arm64"] == ["tests/test_ci_certify_remote.py"]


@pytest.mark.parametrize(
    ("path", "expected_reader"),
    [
        ("tests/powershell/qualify_30x.ps1", "tests/test_qualify_30x.py"),
        ("tests/powershell/qualify_30x_smoke.ps1", "tests/test_qualify_30x.py"),
        ("tests/mockup_store_checks.cjs", "tests/test_mockup_hosted_storage.py"),
        ("tests/mockup_xss_fixture.html", "tests/test_mockup_hosted_storage.py"),
        ("tests/mockup_xss_fixture.js", "tests/test_mockup_hosted_storage.py"),
    ],
)
def test_2292_non_python_test_scripts_with_declared_readers_do_not_select_all(
    path: str, expected_reader: str
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert expected_reader in selected
    assert len(selected) < 20


def test_2292_unreferenced_non_python_test_file_still_fails_open_to_all() -> None:
    assert select_tests(["tests/unknown_unreferenced_script.ps1"]) == "all"
    assert select_tests(["tests/deleted_test_module.py"]) == "all"


@pytest.mark.parametrize(
    "path",
    [
        ".claude/launch.json",
        ".coderabbit.yaml",
        ".devcontainer/devcontainer.json",
        ".greptile/config.json",
        ".shellcheckrc",
        ".vscode/extensions.json",
        ".vscode/settings.json",
    ],
)
def test_2292_editor_and_review_tool_configs_skip_full_cli_suite(path: str) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert not routes([path])["cli"]
    assert routes([path])["docs"]


def test_2292_gitleaks_config_routes_to_ci_policy_not_cli() -> None:
    assert ci_path(".gitleaks.toml")
    assert not routes([".gitleaks.toml"])["cli"]


def _lazy_cli_repo(tmp_path: Path, extra_files: dict[str, str]) -> tuple[Path, str]:
    app = "src/wgsextract_cli"
    files = {
        f"{app}/commands/registry.py": (
            "from importlib import import_module\n"
            "class CommandRegistration:\n"
            "    def __init__(self, module: str, name: str) -> None:\n"
            "        self.module = module\n"
            "        self.name = name\n"
            "    def load(self):\n"
            '        return import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
            "COMMAND_MODULES = tuple(\n"
            "    CommandRegistration(\n"
            "        name,\n"
            '        {"report_issue": "report-issue"}.get(name, name),\n'
            "    )\n"
            '    for name in ("ancestry", "reads", "vcf", "report_issue")\n'
            ")\n"
        ),
        f"{app}/cli/parser.py": (
            "from wgsextract_cli.commands.registry import COMMAND_MODULES\n"
            "def build_parser(*, lazy: bool = False):\n"
            "    if lazy:\n"
            "        return None, None\n"
            "    else:\n"
            "        for m in COMMAND_MODULES:\n"
            "            m.load()\n"
            "    return None, None\n"
            "def parse_args(parser, base, argv):\n"
            "    return None, set()\n"
        ),
        f"{app}/main.py": (
            "from .cli.parser import build_parser, parse_args\n"
            "def main(argv=None):\n"
            "    parser, base = build_parser(lazy=True)\n"
            "    parse_args(parser, base, list(argv or []))\n"
        ),
        "tests/cli_helpers.py": (
            "import subprocess\n"
            "import sys\n"
            "def get_cli_command():\n"
            '    return [sys.executable, "-m", "wgsextract_cli.main"]\n'
            "def run_cli(args):\n"
            "    result = subprocess.run(get_cli_command() + args)\n"
            "    return result.returncode, '', ''\n"
            "def parse_wgsextract(*argv):\n"
            "    from wgsextract_cli.cli.parser import build_parser, parse_args\n"
            "    return parse_args(*build_parser(lazy=True), list(argv))\n"
            "def run_wgsextract(*argv):\n"
            "    from wgsextract_cli.cli.parser import build_parser, parse_args\n"
            "    args, _ = parse_args(*build_parser(lazy=True), list(argv))\n"
            "    args.func(args)\n"
        ),
        **{
            f"{app}/cli/registration/{group}.py": (
                "from wgsextract_cli.cli._lazy import command_handler\n"
                f'cmd = command_handler("wgsextract_cli.commands.{group}", "run")\n'
            )
            for group in ("ancestry", "reads", "vcf", "report_issue")
        },
        **{
            f"{app}/commands/{group}.py": f'NAME = "{group}"\n'
            for group in ("ancestry", "reads", "vcf", "report_issue")
        },
        **extra_files,
    }
    return repository(tmp_path, files), app


def test_2606_inspect_lazy_exports_retain_direct_transitive_and_registry_readers(
    tmp_path: Path,
) -> None:
    app = "src/wgsextract_cli"
    package = f"{app}/commands/inspect"
    root, _ = _lazy_cli_repo(
        tmp_path,
        {
            f"{package}/__init__.py": (ROOT / package / "__init__.py").read_text(),
            f"{package}/dispatch.py": (ROOT / package / "dispatch.py").read_text(),
            f"{package}/vcf.py": "def run_vcf_info(params): pass\n",
            f"{package}/metrics.py": "def sample_sex(): pass\n",
            f"{app}/cli/registration/vcf.py": (
                "from wgsextract_cli.cli._lazy import command_handler\n"
                'cmd = command_handler("wgsextract_cli.commands.inspect", "cmd_inspect")\n'
            ),
            "tests/test_direct.py": (
                "from wgsextract_cli.commands.inspect.vcf import run_vcf_info\n"
            ),
            "tests/inspect_helper.py": (
                "from wgsextract_cli.commands.inspect import run_inspect\n"
            ),
            "tests/test_transitive.py": "from tests.inspect_helper import run_inspect\n",
            "tests/test_alias.py": (
                "from wgsextract_cli.commands import inspect as task\n"
                "run = task.run_inspect\n"
            ),
            "tests/test_star.py": "from wgsextract_cli.commands.inspect import *\n",
            "tests/test_registry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_inspect(): run_wgsextract("vcf")\n'
            ),
            "tests/test_metrics.py": (
                "from wgsextract_cli.commands.inspect.metrics import sample_sex\n"
            ),
        },
    )
    selected = select_tests([f"{package}/vcf.py"], repository=root)
    assert isinstance(selected, list)
    assert set(selected) == {
        "tests/test_direct.py",
        "tests/test_transitive.py",
        "tests/test_alias.py",
        "tests/test_star.py",
        "tests/test_registry.py",
    }
    assert "tests/test_metrics.py" in select_tests(
        [f"{package}/metrics.py"], repository=root
    )


def test_2606_command_scoped_lazy_cli_selects_only_invoked_groups(
    tmp_path: Path,
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_single_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("--outdir", "o", "ancestry", "relate")\n'
            ),
            "tests/test_multi_reads_vcf.py": (
                "from tests.cli_helpers import parse_wgsextract\n"
                "from wgsextract_cli.main import main\n"
                'def test_r(): parse_wgsextract("reads", "align")\n'
                'def test_v(): main(["--json", "vcf", "index"])\n'
            ),
            "tests/test_renamed_cli_name.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_e(): run_wgsextract("report-issue", "--help")\n'
            ),
            "tests/test_immutable_tuple_argv.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def test_t():\n"
                '    argv = ("reads", "align", "--threads", "1")\n'
                '    run_wgsextract(*argv, "--sample", "s")\n'
            ),
            "tests/test_unrelated.py": "import json\n",
        },
    )
    graph = import_graph(root)
    assert graph.lazy_cli_verified
    assert select_tests([f"{app}/commands/ancestry.py"], repository=root) == [
        "tests/test_single_ancestry.py"
    ]
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_immutable_tuple_argv.py",
        "tests/test_multi_reads_vcf.py",
    ]
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_multi_reads_vcf.py"
    ]
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == [
        "tests/test_renamed_cli_name.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "dynamic_var",
            "from tests.cli_helpers import run_wgsextract\n"
            "def test_d(cmd): run_wgsextract(cmd)\n",
        ),
        (
            "help_flag",
            'from wgsextract_cli.main import main\ndef test_h(): main(["--help"])\n',
        ),
        (
            "full_help_flag",
            "from wgsextract_cli.main import main\n"
            'def test_fh(): main(["--full-help"])\n',
        ),
        (
            "help_subcommand",
            "from tests.cli_helpers import run_wgsextract\n"
            'def test_hs(): run_wgsextract("help", "ancestry")\n',
        ),
        (
            "eager_build_parser",
            "from wgsextract_cli.cli.parser import build_parser\n"
            "def test_bp(): build_parser()\n",
        ),
        (
            "unknown_or_alias_command",
            "from tests.cli_helpers import run_wgsextract\n"
            'def test_u(): run_wgsextract("legacy-alias", "sub")\n',
        ),
        (
            "mutated_local_list",
            "from wgsextract_cli.main import main\n"
            "def test_m():\n"
            '    argv = ["ancestry"]\n'
            '    argv.append("--full-help")\n'
            "    main(argv)\n",
        ),
        (
            "no_args_main",
            "from wgsextract_cli.main import main\ndef test_na(): main()\n",
        ),
    ],
)
def test_2606_ambiguous_or_dynamic_cli_calls_fail_closed_to_all_groups(
    tmp_path: Path, case_name: str, source: str
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            f"tests/test_{case_name}.py": source,
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2606_cross_module_local_cli_wrapper_verifies_every_importer(
    tmp_path: Path,
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def _run(*argv): run_wgsextract(*argv)\n"
                'def test_o(): _run("ancestry")\n'
            ),
            "tests/test_literal_importer.py": (
                'from tests.test_owner import _run\ndef test_l(): _run("reads")\n'
            ),
            "tests/test_dynamic_importer.py": (
                "from tests.test_owner import _run\ndef test_d(cmd): _run(cmd)\n"
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_dynamic_importer.py"
    ]
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_dynamic_importer.py",
        "tests/test_literal_importer.py",
    ]
    assert select_tests([f"{app}/commands/ancestry.py"], repository=root) == [
        "tests/test_dynamic_importer.py",
        "tests/test_literal_importer.py",
        "tests/test_owner.py",
    ]


_LAZY_WRAPPER_OWNER = (
    "from wgsextract_cli.cli.parser import build_parser, parse_args\n"
    "def _run(*argv):\n"
    "    args, _ = parse_args(*build_parser(lazy=True), list(argv))\n"
    'def test_o(): _run("ancestry")\n'
)


def test_2786_unverified_lazy_factory_without_boundary_import_fails_closed(
    tmp_path: Path,
) -> None:
    """A re-exported build_parser factory with an unverified use selects every group."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": _LAZY_WRAPPER_OWNER,
            "tests/test_importer.py": (
                "from tests.test_owner import _run, build_parser\n"
                "def _lazy():\n    return build_parser(lazy=True)\n"
                "def test_l():\n"
                '    _run("reads")\n'
                "    p, _ = _lazy()\n"
                '    p.parse_args(["vcf"])\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_importer.py"
    ]
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == [
        "tests/test_importer.py"
    ]


def test_2786_verified_lazy_factory_groups_kept_without_boundary_import(
    tmp_path: Path,
) -> None:
    """Groups proven through a local factory join the imported wrapper's groups."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": _LAZY_WRAPPER_OWNER,
            "tests/test_importer.py": (
                "from tests.test_owner import _run, build_parser\n"
                "def _lazy():\n    return build_parser(lazy=True)\n"
                "def test_l():\n"
                '    _run("reads")\n'
                '    _lazy()[0].parse_args(["vcf"])\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_importer.py"
    ]
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_importer.py"
    ]
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == []


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "direct",
            "from tests.test_owner import build_parser\n"
            'def test_l(): build_parser(lazy=True)[0].parse_args(["vcf"])\n',
        ),
        (
            "aliased",
            "from tests.test_owner import build_parser as bp\n"
            'def test_l(): bp(lazy=True)[0].parse_args(["vcf"])\n',
        ),
        (
            "factory",
            "from tests.test_owner import build_parser\n"
            "def _lazy():\n    return build_parser(lazy=True)\n"
            'def test_l(): _lazy()[0].parse_args(["vcf"])\n',
        ),
    ],
    ids=["direct", "aliased", "factory"],
)
def test_2786_reexported_build_parser_without_wrapper_selects_invoked_group(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """A build_parser re-exported by a verified module counts as a CLI call."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": _LAZY_WRAPPER_OWNER,
            f"tests/test_{case_name}.py": source,
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == []


@pytest.mark.parametrize(
    ("case_name", "files"),
    [
        (
            "unverified_factory",
            {
                "tests/test_unverified_factory.py": (
                    "from tests.test_owner import build_parser\n"
                    "def _lazy():\n    return build_parser(lazy=True)\n"
                    "def test_l():\n"
                    "    p, _ = _lazy()\n"
                    '    p.parse_args(["vcf"])\n'
                ),
            },
        ),
        (
            "module_attribute",
            {
                "tests/test_module_attribute.py": (
                    "from tests import test_owner\n"
                    "def test_l():\n"
                    '    test_owner.build_parser(lazy=True)[0].parse_args(["vcf"])\n'
                ),
            },
        ),
        (
            "nested_import",
            {
                "tests/test_nested_import.py": (
                    "def test_l():\n"
                    "    from tests.test_owner import build_parser\n"
                    '    build_parser(lazy=True)[0].parse_args(["vcf"])\n'
                ),
            },
        ),
        (
            "chained_reexport",
            {
                "tests/relay.py": "from tests.test_owner import build_parser\n",
                "tests/test_chained_reexport.py": (
                    "from tests.relay import build_parser\n"
                    'def test_l(): build_parser(lazy=True)[0].parse_args(["vcf"])\n'
                ),
            },
        ),
    ],
    ids=["unverified_factory", "module_attribute", "nested_import", "chained_reexport"],
)
def test_2786_unproven_reexported_build_parser_fails_closed(
    tmp_path: Path, case_name: str, files: dict[str, str]
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path, {"tests/test_owner.py": _LAZY_WRAPPER_OWNER, **files}
    )
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2606_unrecognized_dynamic_boundary_import_fails_closed_never_zero(
    tmp_path: Path,
) -> None:
    """Counterexample #1: aliased import_module('tests.cli_helpers') must fail closed to all groups."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_aliased_dyn.py": (
                "from importlib import import_module as load\n"
                'def test_x(): load("tests.cli_helpers").run_wgsextract("reads")\n'
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_aliased_dyn.py"
    ]
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_aliased_dyn.py"
    ]


def test_2606_module_qualified_imported_wrapper_call_is_verified_or_fails_closed(
    tmp_path: Path,
) -> None:
    """Counterexample #2: `import tests.test_owner as owner; owner._run(...)` must not miss."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def _run(*argv): run_wgsextract(*argv)\n"
                'def test_o(): _run("ancestry")\n'
            ),
            "tests/test_mod_qual_literal.py": (
                'import tests.test_owner as owner\ndef test_m(): owner._run("reads")\n'
            ),
            "tests/test_mod_qual_dynamic.py": (
                "import tests.test_owner as owner\ndef test_d(cmd): owner._run(cmd)\n"
            ),
        },
    )
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_mod_qual_dynamic.py",
        "tests/test_mod_qual_literal.py",
    ]
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_mod_qual_dynamic.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "indirect_parametrize",
            "import pytest\n"
            "from tests.cli_helpers import run_wgsextract\n"
            '@pytest.mark.parametrize("group", ["reads"], indirect=True)\n'
            "def test_ind(group): run_wgsextract(group)\n",
        ),
        (
            "subscript_mutated_parametrize",
            "import pytest\n"
            "from wgsextract_cli.main import main\n"
            '@pytest.mark.parametrize("argv", [["reads"]])\n'
            "def test_mut(argv):\n"
            '    argv[0] = "vcf"\n'
            "    main(argv)\n",
        ),
        (
            "subscript_mutated_local_list",
            "from wgsextract_cli.main import main\n"
            "def test_mut_local():\n"
            '    argv = ["reads"]\n'
            '    argv[0] = "vcf"\n'
            "    main(argv)\n",
        ),
        (
            "unknown_length_concat",
            "from wgsextract_cli.main import main\n"
            'def prefix(): return ["cfg.toml", "vcf"]\n'
            'def test_cat(): main(["--config"] + prefix() + ["ancestry"])\n',
        ),
        (
            "mutating_wrapper_body",
            "from wgsextract_cli.main import main\n"
            "def _run(argv):\n"
            '    argv[0] = "vcf"\n'
            "    main(argv)\n"
            'def test_mw(): _run(["reads"])\n',
        ),
        (
            "unpatched_bare_main_wrapper",
            "from wgsextract_cli.main import main\n"
            "def _run(*argv):\n"
            '    _unused = ["wgsextract", *argv]\n'
            "    main()\n"
            'def test_bm(): _run("reads")\n',
        ),
        (
            "non_sink_list_copy_get_cli_command",
            "import subprocess\n"
            "from tests.cli_helpers import get_cli_command\n"
            "def test_copy():\n"
            '    cmd = list([*get_cli_command(), "reads"])\n'
            '    cmd[-1] = "vcf"\n'
            "    subprocess.run(cmd)\n",
        ),
    ],
)
def test_2606_soundness_counterexamples_fail_closed_to_all_groups(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """Counterexamples #3, #4, #5 must all fail closed and select unrelated groups."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            f"tests/test_{case_name}.py": source,
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2606_drifted_cli_helpers_disables_lazy_cli_narrowing(tmp_path: Path) -> None:
    """Counterexample #6a: drifted cli_helpers.py contract must disable narrowing."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/cli_helpers.py": (
                "def run_wgsextract(*argv):\n"
                "    from wgsextract_cli.cli.parser import build_parser, parse_args\n"
                '    args, _ = parse_args(*build_parser(lazy=True), ["vcf"])\n'
                "    args.func(args)\n"
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    graph = import_graph(root)
    assert not graph.lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_only_ancestry.py"
    ]


def test_2606_augmented_command_modules_marks_registry_unsafe(tmp_path: Path) -> None:
    """Counterexample #6b: rebinding/augmenting COMMAND_MODULES must fail open."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "src/wgsextract_cli/commands/registry.py": (
                "from importlib import import_module\n"
                "class CommandRegistration:\n"
                "    def __init__(self, module: str, name: str) -> None:\n"
                "        self.module = module\n"
                "        self.name = name\n"
                "    def load(self):\n"
                '        return import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
                "COMMAND_MODULES = tuple(\n"
                '    CommandRegistration(name, name) for name in ("ancestry",)\n'
                ")\n"
                'COMMAND_MODULES = COMMAND_MODULES + (CommandRegistration("vcf", "vcf"),)\n'
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    graph = import_graph(root)
    assert "wgsextract_cli.commands.registry" in graph.unsafe
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == "all"


def test_2606_pep562_non_package_short_import_and_internal_getattr_call(
    tmp_path: Path,
) -> None:
    """Counterexample #7: short `from helper import ...` resolves lazy export; direct `__getattr__` call fails open."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/blue.py": "VALUE = 2\n",
            "tests/helper_blue_target.py": "from wgsextract_cli.blue import VALUE\n",
            "tests/helper_lazy.py": (
                "from importlib import import_module\n"
                '_LAZY_EXPORTS = {"blue": ("tests.helper_blue_target", "VALUE")}\n'
                "def red_only(): return 1\n"
                "def __getattr__(name):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is not None:\n"
                "        mod_name, attr = target\n"
                "        return getattr(import_module(mod_name, __package__), attr)\n"
                "    raise AttributeError(name)\n"
            ),
            "tests/helper_direct_getattr.py": (
                "from importlib import import_module\n"
                '_LAZY_EXPORTS = {"blue": ("tests.helper_blue_target", "VALUE")}\n'
                'def Sneaky(): return __getattr__("blue")\n'
                "def __getattr__(name):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is not None:\n"
                "        mod_name, attr = target\n"
                "        return getattr(import_module(mod_name, __package__), attr)\n"
                "    raise AttributeError(name)\n"
            ),
            "tests/test_short_import_blue.py": "from helper_lazy import blue\n",
            "tests/test_short_import_red.py": "from helper_lazy import red_only\n",
            "tests/test_sneaky.py": "from tests.helper_direct_getattr import Sneaky\n",
        },
    )
    graph = import_graph(root)
    assert "tests.helper_lazy" in graph.lazy_exports
    assert "tests.helper_direct_getattr" not in graph.lazy_exports
    assert "tests.helper_direct_getattr" in graph.unsafe
    assert select_tests(["src/wgsextract_cli/blue.py"], repository=root) == [
        "tests/test_short_import_blue.py",
        "tests/test_sneaky.py",
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "relative_dynamic_import_alongside_literal",
            "from importlib import import_module\n"
            "from tests.cli_helpers import run_wgsextract\n"
            "def test_dyn():\n"
            '    run_wgsextract("reads")\n'
            '    import_module(".cli_helpers", "tests").run_wgsextract("vcf")\n',
        ),
        (
            "mutable_list_parametrize_fixture_mutation",
            "import pytest\n"
            "from wgsextract_cli.main import main\n"
            "@pytest.fixture\n"
            'def mutator(request): request.node.callspec.params["argv"][0] = "vcf"\n'
            '@pytest.mark.parametrize("argv", [["reads"]])\n'
            "def test_p(argv, mutator): main(argv)\n",
        ),
        (
            "concat_prefix_before_get_cli_command_sink",
            "import subprocess\n"
            "from tests.cli_helpers import get_cli_command\n"
            "def test_pref(prefix):\n"
            '    subprocess.run(prefix + [*get_cli_command(), "reads"])\n',
        ),
        (
            "multi_item_with_second_sys_argv_patch",
            "import sys\n"
            "from unittest.mock import patch\n"
            "from wgsextract_cli.main import main\n"
            "def _run(*argv):\n"
            '    with patch.object(sys, "argv", ["wgsextract", *argv]), patch.object(sys, "argv", ["wgsextract", "vcf"]):\n'
            "        main()\n"
            'def test_multi(): _run("reads")\n',
        ),
    ],
)
def test_2606_r3_fail_closed_counterexamples_select_all_groups(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """R3 counterexamples #1, #3, #4, #5 must all fail closed to all command groups."""
    files = {f"tests/test_{case_name}.py": source}
    include_control = case_name == "relative_dynamic_import_alongside_literal"
    if include_control:
        files["tests/test_immutable_tuple_param.py"] = (
            "import pytest\n"
            "from wgsextract_cli.main import main\n"
            '@pytest.mark.parametrize("argv", [("reads",)])\n'
            "def test_t(argv): main(argv)\n"
        )
    root, app = _lazy_cli_repo(tmp_path, files)
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]
    if include_control:
        assert select_tests([f"{app}/commands/reads.py"], repository=root) == sorted(
            [f"tests/test_{case_name}.py", "tests/test_immutable_tuple_param.py"]
        )


def test_2606_r3_relative_and_dual_bindings_to_imported_wrapper(
    tmp_path: Path,
) -> None:
    """R3 counterexample #2: relative import & dual bindings to a wrapper module are all verified."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/__init__.py": "",
            "tests/test_owner.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def _run(*argv): run_wgsextract(*argv)\n"
                'def test_o(): _run("ancestry")\n'
            ),
            "tests/test_dual_binding.py": (
                "import tests.test_owner as a\n"
                "from . import test_owner as b\n"
                'def test_dual(): a._run("reads"); b._run("vcf")\n'
            ),
            "tests/test_rel_dynamic.py": (
                "from . import test_owner as b\ndef test_d(cmd): b._run(cmd)\n"
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_dual_binding.py",
        "tests/test_rel_dynamic.py",
    ]
    assert select_tests([f"{app}/commands/report_issue.py"], repository=root) == [
        "tests/test_rel_dynamic.py"
    ]


def test_2606_r3_drifted_main_argv_and_import_time_registry_loop_fail_closed(
    tmp_path: Path,
) -> None:
    """R3 counterexample #6: hardcoded argv in main.py disables narrowing; top-level registry loop fails open."""
    root_main, app = _lazy_cli_repo(
        tmp_path / "hardcoded_main",
        {
            "src/wgsextract_cli/main.py": (
                "from .cli.parser import build_parser, parse_args\n"
                "def main(argv=None):\n"
                "    parser, base = build_parser(lazy=True)\n"
                '    parse_args(parser, base, ["vcf"])\n'
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert not import_graph(root_main).lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root_main) == [
        "tests/test_only_ancestry.py"
    ]

    root_reg, app2 = _lazy_cli_repo(
        tmp_path / "import_time_reg",
        {
            "src/wgsextract_cli/commands/registry.py": (
                "from importlib import import_module\n"
                "class CommandRegistration:\n"
                "    def __init__(self, module: str, name: str) -> None:\n"
                "        self.module = module\n"
                "        self.name = name\n"
                "    def load(self):\n"
                '        return import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
                "COMMAND_MODULES = tuple(\n"
                '    CommandRegistration(name, name) for name in ("ancestry", "vcf")\n'
                ")\n"
                "for entry in COMMAND_MODULES:\n"
                "    entry.load()\n"
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert "wgsextract_cli.commands.registry" in import_graph(root_reg).unsafe
    assert select_tests([f"{app2}/commands/vcf.py"], repository=root_reg) == "all"


def test_2606_r3_importing_dunder_getattr_from_pep562_module_fails_open(
    tmp_path: Path,
) -> None:
    """R3 counterexample #7: `from helper_lazy import __getattr__ as lookup` fails open to all lazy exports."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/blue.py": "VALUE = 2\n",
            "tests/helper_blue_target.py": "from wgsextract_cli.blue import VALUE\n",
            "tests/helper_lazy.py": (
                "from importlib import import_module\n"
                '_LAZY_EXPORTS = {"blue": ("tests.helper_blue_target", "VALUE")}\n'
                "def red_only(): return 1\n"
                "def __getattr__(name):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is not None:\n"
                "        mod_name, attr = target\n"
                "        return getattr(import_module(mod_name, __package__), attr)\n"
                "    raise AttributeError(name)\n"
            ),
            "tests/test_import_getattr.py": (
                "from helper_lazy import __getattr__ as lookup\n"
                'def test_g(): assert lookup("blue") == 2\n'
            ),
            "tests/test_red_only.py": "from helper_lazy import red_only\n",
        },
    )
    graph = import_graph(root)
    assert "__getattr__" not in graph.lazy_defined.get("tests.helper_lazy", set())
    assert select_tests(["src/wgsextract_cli/blue.py"], repository=root) == [
        "tests/test_import_getattr.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "reassigned_import_module_binding",
            "from importlib import import_module\n"
            "from tests.cli_helpers import run_wgsextract\n"
            "def test_r():\n"
            '    run_wgsextract("reads")\n'
            "    load = import_module\n"
            '    load("tests.cli_helpers").run_wgsextract("vcf")\n',
        ),
        (
            "non_pytest_param_factory",
            "import pytest\n"
            "from wgsextract_cli.main import main\n"
            "class factory:\n"
            '    @staticmethod\n    def param(_x): return ("vcf",)\n'
            '@pytest.mark.parametrize("argv", [factory.param(("reads",))])\n'
            "def test_fp(argv): main(argv)\n",
        ),
        (
            "with_as_patched_sys_argv",
            "import sys\n"
            "from unittest.mock import patch\n"
            "from wgsextract_cli.main import main\n"
            "def _run(*argv):\n"
            '    with patch.object(sys, "argv", ["wgsextract", *argv]) as patched:\n'
            '        patched[1] = "vcf"\n'
            "        main()\n"
            'def test_p(): _run("reads")\n',
        ),
    ],
)
def test_2606_r4_fail_closed_counterexamples(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """R4 counterexamples #1, #3, #5 must all fail closed to all command groups."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            f"tests/test_{case_name}.py": source,
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2606_r4_dunder_dict_on_wrapper_module_alias_fails_closed(
    tmp_path: Path,
) -> None:
    """R4 counterexample #2: reflective `b.__dict__['_run']('vcf')` on wrapper module alias fails closed."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_owner.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def _run(*argv): run_wgsextract(*argv)\n"
                'def test_o(): _run("ancestry")\n'
            ),
            "tests/test_dunder_access.py": (
                "import tests.test_owner as b\n"
                "def test_d():\n"
                '    b._run("reads")\n'
                '    b.__dict__["_run"]("vcf")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_dunder_access.py"
    ]


def test_2606_r4_main_ifexp_body_and_registry_classdef_preload_fail_closed(
    tmp_path: Path,
) -> None:
    """R4 counterexample #6: `list(['vcf'] if argv is None else argv)` and ClassDef preload fail closed."""
    root_main, app = _lazy_cli_repo(
        tmp_path / "ifexp_main",
        {
            "src/wgsextract_cli/main.py": (
                "import sys\n"
                "from .cli.parser import build_parser, parse_args\n"
                "def main(argv=None):\n"
                "    parser, base = build_parser(lazy=True)\n"
                '    parse_args(parser, base, list(["vcf"] if argv is None else argv))\n'
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert not import_graph(root_main).lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root_main) == [
        "tests/test_only_ancestry.py"
    ]

    root_reg, app2 = _lazy_cli_repo(
        tmp_path / "classdef_reg",
        {
            "src/wgsextract_cli/commands/registry.py": (
                "from importlib import import_module\n"
                "class CommandRegistration:\n"
                "    def __init__(self, module: str, name: str) -> None:\n"
                "        self.module = module\n"
                "        self.name = name\n"
                "    def load(self):\n"
                '        return import_module(f"wgsextract_cli.cli.registration.{self.module}")\n'
                "COMMAND_MODULES = tuple(\n"
                '    CommandRegistration(name, name) for name in ("ancestry", "vcf")\n'
                ")\n"
                "class Preload:\n"
                "    loaded = [entry.load() for entry in COMMAND_MODULES]\n"
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert "wgsextract_cli.commands.registry" in import_graph(root_reg).unsafe
    assert select_tests([f"{app2}/commands/vcf.py"], repository=root_reg) == "all"


def test_2606_r4_dunder_getattr_key_in_lazy_exports_fails_open(
    tmp_path: Path,
) -> None:
    """R4 counterexample #7: `__getattr__` as a `_LAZY_EXPORTS` key is rejected and fails open."""
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/red.py": "VALUE = 1\n",
            "src/wgsextract_cli/blue.py": "VALUE = 2\n",
            "tests/helper_red.py": "from wgsextract_cli.red import VALUE\n",
            "tests/helper_blue.py": "from wgsextract_cli.blue import VALUE\n",
            "tests/helper_tricky.py": (
                "from importlib import import_module\n"
                "_LAZY_EXPORTS = {\n"
                '    "__getattr__": ("tests.helper_red", "VALUE"),\n'
                '    "blue": ("tests.helper_blue", "VALUE"),\n'
                "}\n"
                "def __getattr__(name):\n"
                "    target = _LAZY_EXPORTS.get(name)\n"
                "    if target is not None:\n"
                "        mod_name, attr = target\n"
                "        return getattr(import_module(mod_name, __package__), attr)\n"
                "    raise AttributeError(name)\n"
            ),
            "tests/test_lookup.py": (
                "from helper_tricky import __getattr__ as lookup\n"
                'def test_l(): assert lookup("blue") == 2\n'
            ),
        },
    )
    graph = import_graph(root)
    assert "tests.helper_tricky" not in graph.lazy_exports
    assert "tests.helper_tricky" in graph.unsafe
    assert select_tests(["src/wgsextract_cli/blue.py"], repository=root) == [
        "tests/test_lookup.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "from_importlib_dunder_import",
            "from importlib import __import__ as load\n"
            "from tests.cli_helpers import run_wgsextract\n"
            "def test_imp():\n"
            '    run_wgsextract("reads")\n'
            '    load("tests.cli_helpers").run_wgsextract("vcf")\n',
        ),
        (
            "rebound_pytest_alias",
            "import pytest\n"
            "import pytest as p\n"
            "from wgsextract_cli.main import main\n"
            "class factory:\n"
            '    @staticmethod\n    def param(_x): return ("vcf",)\n'
            "p = factory\n"
            '@pytest.mark.parametrize("argv", [p.param(("reads",))])\n'
            "def test_rp(argv): main(argv)\n",
        ),
        (
            "fake_object_context_manager_main",
            "import contextlib, sys\n"
            "from wgsextract_cli.main import main\n"
            "class fake:\n"
            "    @staticmethod\n"
            "    def object(_o, _a, _v): return contextlib.nullcontext()\n"
            "def _run(*argv):\n"
            '    with fake.object(sys, "argv", ["wgsextract", *argv]):\n'
            "        main()\n"
            'def test_fake(): _run("reads")\n',
        ),
        (
            "match_case_rebound_pytest_alias",
            "import pytest\n"
            "import pytest as p\n"
            "from wgsextract_cli.main import main\n"
            "class factory:\n"
            '    @staticmethod\n    def param(_x): return ("vcf",)\n'
            "match factory:\n"
            "    case p:\n"
            "        pass\n"
            '@pytest.mark.parametrize("argv", [p.param(("reads",))])\n'
            "def test_mp(argv): main(argv)\n",
        ),
        (
            "mutated_mock_patch_attribute",
            "import contextlib, sys\n"
            "from unittest import mock\n"
            "from wgsextract_cli.main import main\n"
            "class fake:\n"
            "    @staticmethod\n"
            "    def object(_o, _a, _v): return contextlib.nullcontext()\n"
            "mock.patch = fake\n"
            "def _run(*argv):\n"
            '    with mock.patch.object(sys, "argv", ["wgsextract", *argv]):\n'
            "        main()\n"
            'def test_mp2(): _run("reads")\n',
        ),
    ],
)
def test_2606_r5_p1_fail_closed_regressions(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """R5 P1 #1, #3, #5 must fail closed to all command groups."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            f"tests/test_{case_name}.py": source,
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2606_r5_p1_dunder_only_wrapper_module_access_fails_closed(
    tmp_path: Path,
) -> None:
    """R5 P1 #2: `from . import test_owner as b; b.__dict__['_run']('vcf')` with NO direct wrapper call fails closed."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/__init__.py": "",
            "tests/test_owner.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                "def _run(*argv): run_wgsextract(*argv)\n"
                'def test_o(): _run("ancestry")\n'
            ),
            "tests/test_dunder_only.py": (
                "from . import test_owner as b\n"
                'def test_d(): b.__dict__["_run"]("vcf")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_dunder_only.py"
    ]


def test_2606_r5_p1_rebound_sys_in_main_disables_lazy_cli_narrowing(
    tmp_path: Path,
) -> None:
    """R5 P1 #6: `import sys; sys = fake_sys` in main.py must disable lazy CLI narrowing."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "src/wgsextract_cli/main.py": (
                "import sys\n"
                "from .cli.parser import build_parser, parse_args\n"
                "class _FakeSys:\n"
                '    argv = ["wgsextract", "vcf"]\n'
                "sys = _FakeSys()\n"
                "def main(argv=None):\n"
                "    parser, base = build_parser(lazy=True)\n"
                "    parse_args(parser, base, list(sys.argv[1:] if argv is None else argv))\n"
            ),
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert not import_graph(root).lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_only_ancestry.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "match_rebind_local_argv",
            (
                "from wgsextract_cli.main import main\n"
                "def test_case():\n"
                '    argv = ("reads", "align")\n'
                '    match ("vcf", "index"):\n'
                "        case argv:\n"
                "            pass\n"
                "    main(argv)\n"
            ),
        ),
        (
            "except_rebind_local_argv",
            (
                "from wgsextract_cli.main import main\n"
                "def test_case():\n"
                '    argv = ("reads", "align")\n'
                "    try:\n"
                '        raise RuntimeError("boom")\n'
                "    except RuntimeError as argv:\n"
                "        main(argv)\n"
            ),
        ),
        (
            "match_rebind_parametrized_argv",
            (
                "import pytest\n"
                "from wgsextract_cli.main import main\n"
                '@pytest.mark.parametrize("argv", [("reads", "align")])\n'
                "def test_case(argv):\n"
                '    match ("vcf", "index"):\n'
                "        case argv:\n"
                "            pass\n"
                "    main(argv)\n"
            ),
        ),
        (
            "match_rebind_wrapper_param",
            (
                "from wgsextract_cli.main import main\n"
                "def _run(argv):\n"
                '    match ("vcf", "index"):\n'
                "        case argv:\n"
                "            pass\n"
                "    return main(argv)\n"
                'def test_case(): _run(["reads", "align"])\n'
            ),
        ),
    ],
)
def test_2606_pattern_and_except_rebind_of_argv_fails_closed(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """PR #2706 Copilot thread: pattern captures and except bindings on argv must fail closed."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            f"tests/test_{case_name}.py": source,
            "tests/test_only_ancestry.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test_a(): run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        f"tests/test_{case_name}.py"
    ]


def test_2292_real_checkout_lazy_cli_verified() -> None:
    """Guard against silent regression of lazy CLI verification on the real checkout."""
    assert import_graph(ROOT).lazy_cli_verified


_VALID_REAL_BUILD_PARSER_VCF_HELPERS = (
    "import functools\n"
    "@functools.lru_cache(maxsize=32)\n"
    "def _cached_parser_for(snapshot, command_names, lazy):\n"
    "    del snapshot, command_names\n"
    "    return _real_build_parser()(lazy=lazy)\n"
    "@functools.cache\n"
    "def _real_build_parser():\n"
    "    from wgsextract_cli.cli import parser as cli_parser\n"
    "    return cli_parser.build_parser\n"
    "def cached_lazy_parser():\n"
    "    return _cached_parser_for((), (), True)\n"
    "def fast_run_wgsextract(*argv):\n"
    "    from wgsextract_cli.cli.parser import parse_args\n"
    "    args, _ = parse_args(*cached_lazy_parser(), list(argv))\n"
    "    args.func(args)\n"
    "def fast_parse_and_dispatch(argv):\n"
    "    from wgsextract_cli.cli.parser import parse_args\n"
    "    args, explicit = parse_args(*cached_lazy_parser(), list(argv))\n"
    "    args.func(args)\n"
)


def test_2292_vcf_cli_helpers_real_build_parser_verified(tmp_path: Path) -> None:
    """Verified _real_build_parser()(lazy=lazy) keeps lazy CLI selection active."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/_vcf_cli_helpers.py": _VALID_REAL_BUILD_PARSER_VCF_HELPERS,
            "tests/test_only_ancestry.py": (
                "from tests._vcf_cli_helpers import fast_run_wgsextract\n"
                'def test_a(): fast_run_wgsextract("ancestry")\n'
            ),
            "tests/test_only_vcf.py": (
                "from tests._vcf_cli_helpers import fast_run_wgsextract\n"
                'def test_v(): fast_run_wgsextract("vcf")\n'
            ),
        },
    )
    assert import_graph(root).lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_only_vcf.py"
    ]


@pytest.mark.parametrize(
    ("case_name", "source"),
    [
        (
            "wrong_return_attr",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return cli_parser.build_parser", "return cli_parser.parse_args"
            ),
        ),
        (
            "wrong_import_module",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "from wgsextract_cli.cli import parser as cli_parser",
                "from wgsextract_cli.commands import registry as cli_parser",
            ),
        ),
        (
            "rebound_getter",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS
            + "_real_build_parser = lambda: None\n",
        ),
        (
            "hardcoded_lazy_false",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return _real_build_parser()(lazy=lazy)",
                "return _real_build_parser()(lazy=False)",
            ),
        ),
        (
            "rebound_lazy_param",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "del snapshot, command_names\n",
                "del snapshot, command_names\n    lazy = False\n",
            ),
        ),
        (
            "kwonly_lazy_default_false",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "def _cached_parser_for(snapshot, command_names, lazy):\n",
                "def _cached_parser_for(snapshot, command_names, mode, *, lazy=False):\n",
            ),
        ),
        (
            "swapped_lazy_position",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "def _cached_parser_for(snapshot, command_names, lazy):\n",
                "def _cached_parser_for(snapshot, lazy, command_names):\n",
            ),
        ),
        (
            "dead_branch_fake_call_returns_eager",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "    return _real_build_parser()(lazy=lazy)\n",
                "    if False:\n"
                "        _real_build_parser()(lazy=lazy)\n"
                "    return _real_build_parser()(lazy=False)\n",
            ),
        ),
        (
            "rebound_cached_lazy_parser",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS
            + "def cached_eager_parser():\n"
            + "    return _cached_parser_for((), (), False)\n"
            + "cached_lazy_parser = cached_eager_parser\n",
        ),
        (
            "rebound_cached_parser_for",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS
            + "_cached_parser_for = lambda *a, **k: None\n",
        ),
        (
            "unverified_decorator",
            "def force_eager(fn):\n    return fn\n"
            + _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "@functools.lru_cache(maxsize=32)\n",
                "@force_eager\n",
            ),
        ),
        (
            "shadowed_functools_decorator",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "import functools\n",
                "import functools\nfunctools = object()\n",
            ),
        ),
        (
            "decorated_cached_lazy_parser",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "def cached_lazy_parser():\n",
                "@functools.cache\ndef cached_lazy_parser():\n",
            ),
        ),
        (
            "unverified_other_build_parser",
            "class _Other:\n"
            "    @staticmethod\n"
            "    def build_parser(*, lazy=False):\n"
            "        return (lazy, None)\n"
            "other = _Other()\n"
            + _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return _real_build_parser()(lazy=lazy)",
                "return other.build_parser(lazy=lazy)",
            ),
        ),
        (
            "unexpected_keyword_arg_to_cached_parser_for",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return _cached_parser_for((), (), True)",
                "return _cached_parser_for((), (), True, unexpected=True)",
            ),
        ),
        (
            "extra_positional_arg_to_cached_parser_for",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return _cached_parser_for((), (), True)",
                "return _cached_parser_for((), (), True, 'extra')",
            ),
        ),
        (
            "param_shadows_cached_lazy_parser",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "def fast_run_wgsextract(*argv):\n",
                "def cached_eager_parser():\n"
                "    return _cached_parser_for((), (), False)\n"
                "def fast_run_wgsextract(*argv, cached_lazy_parser=cached_eager_parser):\n",
            ),
        ),
        (
            "dead_import_after_return",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "    return _real_build_parser()(lazy=lazy)\n",
                "    return make_parser(lazy=lazy)\n"
                "    from wgsextract_cli.cli.parser import build_parser as make_parser\n",
            ),
        ),
        (
            "untrusted_parse_args_import",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "from wgsextract_cli.cli.parser import parse_args",
                "from another_module import parse_args",
            ),
        ),
        (
            "untrusted_dispatch_command_import",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.removesuffix("    args.func(args)\n")
            + "    from another_module import dispatch_command\n"
            + "    dispatch_command(args, explicit)\n",
        ),
        (
            "replaced_run_dispatch",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "    args.func(args)\n",
                "    parse_args(*cached_lazy_parser(), ['vcf'])[0].func(args)\n",
                1,
            ),
        ),
        (
            "swapped_parse_targets",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "    args, _ = parse_args", "    _, args = parse_args"
            ).replace("    args.func(args)\n", "    _.func(args)\n", 1),
        ),
        (
            "replaced_parse_and_dispatch",
            _VALID_REAL_BUILD_PARSER_VCF_HELPERS.removesuffix("    args.func(args)\n")
            + "    dispatch_command(explicit, args)\n",
        ),
        (
            "wildcard_module_import_shadows_parser",
            "from wgsextract_cli.cli.parser import build_parser\n"
            "from other_mod import *\n"
            + _VALID_REAL_BUILD_PARSER_VCF_HELPERS.replace(
                "return _real_build_parser()(lazy=lazy)",
                "return build_parser(lazy=lazy)",
            ),
        ),
    ],
)
def test_2292_vcf_cli_helpers_real_build_parser_fails_closed(
    tmp_path: Path, case_name: str, source: str
) -> None:
    """Any unverified mutation of _real_build_parser or lazy must fail closed."""
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/_vcf_cli_helpers.py": source,
            "tests/test_only_ancestry.py": (
                "from tests._vcf_cli_helpers import fast_run_wgsextract\n"
                'def test_a(): fast_run_wgsextract("ancestry")\n'
            ),
        },
    )
    assert not import_graph(root).lazy_cli_verified, case_name
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_only_ancestry.py"
    ]


def test_2292_packaged_data_assets_narrow_selection_and_unknown_fails_open() -> None:
    """Mapped packaged data assets select their readers instead of 'all'."""
    expected_consumers = {
        "src/wgsextract_cli/assets/reference/seed_genomes.csv": "tests/test_ref_commands.py",
        "src/wgsextract_cli/assets/reference/reference_ncounts.tsv": "tests/test_ref_commands.py",
        "src/wgsextract_cli/assets/resource_terms/rights.json": "tests/test_ref_commands.py",
        "src/wgsextract_cli/assets/resource_mirrors.json": "tests/test_resource_mirrors.py",
        "src/wgsextract_cli/ydna/yleaf_native/trees.json": "tests/test_yleaf_native.py",
        "src/wgsextract_cli/ydna/yleaf_native/data_manifest.json": "tests/test_yleaf_native.py",
        "src/wgsextract_cli/core/haplogrep_trees.json": "tests/test_lineage_haplogroups.py",
    }
    for asset, consumer in expected_consumers.items():
        selected = select_tests([asset], repository=ROOT)
        assert isinstance(selected, list), asset
        assert consumer in selected, (asset, consumer)
    assert (
        select_tests(
            ["src/wgsextract_cli/assets/unknown_runtime_table.tsv"], repository=ROOT
        )
        == "all"
    )


def test_2292_packaged_asset_missing_declared_reader_fails_open(
    tmp_path: Path,
) -> None:
    """If a declared packaged-asset reader is missing, selection fails open to 'all'."""
    root = tmp_path / "repo"
    for rel, content in {
        "src/wgsextract_cli/__init__.py": "",
        "src/wgsextract_cli/core/__init__.py": "",
        "src/wgsextract_cli/core/haplogrep_trees.json": "{}",
        "tests/test_smoke.py": "def test_ok(): pass\n",
    }.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    assert (
        select_tests(["src/wgsextract_cli/core/haplogrep_trees.json"], repository=root)
        == "all"
    )


def test_2292_packaged_asset_deleted_file_fails_open(tmp_path: Path) -> None:
    """Deleting a mapped packaged asset fails open to 'all' even when its reader exists."""
    root = tmp_path / "repo"
    for rel, content in {
        "src/wgsextract_cli/__init__.py": "",
        "src/wgsextract_cli/core/__init__.py": "",
        "src/wgsextract_cli/core/haplogrep_trees.py": "MANIFEST = {}\n",
        "tests/test_smoke.py": "def test_ok(): pass\n",
    }.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    assert (
        select_tests(["src/wgsextract_cli/core/haplogrep_trees.json"], repository=root)
        == "all"
    )


_CHILD_COMMAND_STUBS = {
    "src/wgsextract_cli/core/online_only.py": "def child_args(): return []\n",
    "src/wgsextract_cli/core/config.py": "def config_args(**_): return []\n",
    "src/wgsextract_cli/core/utils.py": "def run_command(*_, **__): return None\n",
    "src/wgsextract_cli/core/workspace_activity.py": (
        "def forward_workspace_admission(command): return command\n"
    ),
}


@pytest.mark.parametrize(
    ("body", "helper_edit", "selected"),
    [
        ('run_child_command("reads", args, keep_awake=None)', None, False),
        # The helper runs the command, so changing the arguments first, or
        # passing them from elsewhere, still starts "reads".
        ('args.insert(0, "vcf"); run_child_command("reads", args)', None, False),
        ("run_child_command(args[0], args)", None, True),
        ("run_child_command(*args)", None, True),
        ("run_child_command(group=args[0], args=args)", None, True),
        ("(run_child_command,)[0](*args)", None, True),
        (
            'run_child_command("reads", args); run_child_command(args[0], [])',
            None,
            True,
        ),
        ('run_child_command("help", args)', None, True),
        (
            'run_child_command("reads", args)',
            (
                "                group,\n                *args,\n",
                "                *args,\n                group,\n",
            ),
            True,
        ),
        (
            'run_child_command("reads", args)',
            ("    return run_command(", "    args = ['vcf']\n    return run_command("),
            True,
        ),
        (
            'run_child_command("reads", args)',
            (
                "from collections.abc import Sequence\n",
                "from collections.abc import Sequence\nfrom os import system as run_command\n",
            ),
            True,
        ),
    ],
)
def test_2606_child_command_selects_the_group_it_runs(
    tmp_path: Path, body: str, helper_edit: tuple[str, str] | None, selected: bool
) -> None:
    helper = "src/wgsextract_cli/core/child_command.py"
    source = (ROOT / helper).read_text(encoding="utf-8")
    if helper_edit is not None:
        assert source.count(helper_edit[0]) == 1
        source = source.replace(*helper_edit)
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            helper: source,
            **_CHILD_COMMAND_STUBS,
            "src/wgsextract_cli/commands/ancestry.py": (
                "from wgsextract_cli.core.child_command import run_child_command\n"
                f"def run(args):\n    {body}\n"
            ),
            "tests/test_step.py": "from wgsextract_cli.commands import ancestry\n",
        },
    )
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_step.py"
    ]
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == (
        ["tests/test_step.py"] if selected else []
    )


@pytest.mark.parametrize(
    ("source", "selected"),
    [
        (
            'patch("wgsextract_cli.core.child_command.run_command", print)\n'
            "from wgsextract_cli.commands import ancestry\n",
            False,
        ),
        (
            'patch("wgsextract_cli.core.child_command.sys", print)\n'
            "from wgsextract_cli.commands import ancestry\n",
            True,
        ),
        ("from wgsextract_cli.core import child_command\n", True),
        ("import wgsextract_cli.core.child_command as child\n", True),
        (
            "from wgsextract_cli.commands.ancestry import run_child_command\n"
            "def test(args): run_child_command(args[0], [])\n",
            True,
        ),
    ],
)
def test_2606_child_command_reached_another_way_selects_every_group(
    tmp_path: Path, source: str, selected: bool
) -> None:
    helper = "src/wgsextract_cli/core/child_command.py"
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            helper: (ROOT / helper).read_text(encoding="utf-8"),
            **_CHILD_COMMAND_STUBS,
            "src/wgsextract_cli/commands/ancestry.py": (
                "from wgsextract_cli.core.child_command import run_child_command\n"
                'def run(args): run_child_command("reads", args)\n'
            ),
            "tests/test_step.py": f"from unittest.mock import patch\n{source}",
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == (
        ["tests/test_step.py"] if selected else []
    )


def test_2606_empty_child_command_module_selects_every_group(tmp_path: Path) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "src/wgsextract_cli/core/child_command.py": "",
            "tests/test_step.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                'def test(): run_wgsextract("reads")\n'
            ),
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_step.py"
    ]


def test_2606_annotation_chain_starts_only_annotate_commands() -> None:
    graph = import_graph(ROOT)
    assert graph.lazy_cli_verified
    chain = "wgsextract_cli.commands.annotate.chain"
    assert graph.module_cli_groups[chain] == {"annotate"}


@pytest.mark.parametrize(
    ("statement", "selected"),
    [
        ("from importlib.resources import files", False),
        ('from importlib.resources import files; files("wgsextract_cli")', False),
        (
            "from importlib.resources import as_file, files as f; "
            'f("wgsextract_cli.commands")',
            False,
        ),
        ("from importlib.resources import files, import_module", True),
        ("from importlib import resources", True),
        ("import importlib.resources", True),
        ('from importlib.resources import files; files("wgsextract_cli.main")', True),
        # files() imports its anchor, so a computed one can load any command.
        ("from importlib.resources import files; files(path)", True),
        ("from importlib.resources import files; files()", True),
        ("from importlib.resources import files; files(*path)", True),
        ('from importlib.resources import files; files(anchor="wgsextract_cli")', True),
        ("from importlib.resources import files; load = files", True),
        ('from importlib.resources import files; files("tests.other")', True),
        ('from importlib.resources import files; files("wgsextract_cli.gone")', True),
    ],
)
def test_2606_package_data_readers_keep_the_command_group(
    tmp_path: Path, statement: str, selected: bool
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_data.py": (
                f'path = "wgsextract_cli"\n{statement}\n'
                "from tests.cli_helpers import run_wgsextract\n"
                'def test(): run_wgsextract("reads")\n'
            ),
            "src/wgsextract_cli/__init__.py": "",
            "src/wgsextract_cli/commands/__init__.py": "",
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == (
        ["tests/test_data.py"] if selected else []
    )


def test_2606_computed_package_data_anchor_selects_the_command_it_imports(
    tmp_path: Path,
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_data.py": (
                "from importlib.resources import files\n"
                "from tests.cli_helpers import parse_wgsextract\n"
                "def test():\n"
                '    group = "vcf"\n'
                '    files(f"wgsextract_cli.cli.registration.{group}")\n'
                '    parse_wgsextract("reads", "sort")\n'
            )
        },
    )
    for group in ("reads", "vcf"):
        assert select_tests(
            [f"{app}/cli/registration/{group}.py"], repository=root
        ) == ["tests/test_data.py"]


@pytest.mark.parametrize(
    "use",
    [
        "from tests.data_helper import files\nfiles(path)",
        "from tests import data_helper\ndata_helper.files(path)",
        "from tests.data_helper import *\nfiles(path)",
        'from tests import data_helper\ngetattr(data_helper, "files")(path)',
    ],
)
def test_2606_reexported_package_data_reader_selects_every_group(
    tmp_path: Path, use: str
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/data_helper.py": (
                "from importlib.resources import files\n"
                "from tests.cli_helpers import run_wgsextract\n"
                'def read(): run_wgsextract("reads")\n'
            ),
            "tests/test_data.py": f"path = input()\n{use}\n",
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_data.py"
    ]


@pytest.mark.parametrize(
    ("argv", "selected"),
    [
        ('"--config", path, "--version"', False),
        ('"--config", path, "--version", *path', True),
        ('"--config", "--version"', True),
    ],
)
def test_2606_version_after_global_options_runs_no_command(
    tmp_path: Path, argv: str, selected: bool
) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_version.py": (
                "from tests.cli_helpers import run_wgsextract\n"
                f"def test(path): run_wgsextract({argv})\n"
            )
        },
    )
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == (
        ["tests/test_version.py"] if selected else []
    )


def test_2606_install_cached_build_parser_narrows_and_fails_closed_on_drift(
    tmp_path: Path,
) -> None:
    """Verified _vcf_cli_helpers + install_cached_build_parser preserves narrowing."""
    verified_helper = (
        "import functools\n"
        "@functools.lru_cache(maxsize=8)\n"
        "def _cached_parser_for(snapshot, command_names, lazy):\n"
        "    del snapshot, command_names\n"
        "    return _real_build_parser()(lazy=lazy)\n"
        "@functools.cache\n"
        "def _real_build_parser():\n"
        "    from wgsextract_cli.cli import parser as cli_parser\n"
        "    return cli_parser.build_parser\n"
        "def cached_lazy_parser():\n"
        "    return _cached_parser_for((), (), True)\n"
        "def cached_eager_parser():\n"
        "    return _cached_parser_for((), (), False)\n"
        "def install_cached_build_parser(monkeypatch):\n"
        "    from wgsextract_cli.cli import parser as cli_parser\n"
        "    _real_build_parser()\n"
        "    def _cached(*, lazy: bool = False):\n"
        "        return cached_lazy_parser() if lazy else cached_eager_parser()\n"
        '    monkeypatch.setattr(cli_parser, "build_parser", _cached)\n'
        "def fast_run_wgsextract(*argv):\n"
        "    from wgsextract_cli.cli.parser import parse_args\n"
        "    args, _ = parse_args(*cached_lazy_parser(), list(argv))\n"
        "    args.func(args)\n"
        "def fast_parse_and_dispatch(argv):\n"
        "    from wgsextract_cli.cli.parser import parse_args\n"
        "    args, explicit = parse_args(*cached_lazy_parser(), list(argv))\n"
        "    args.func(args)\n"
    )
    root, app = _lazy_cli_repo(
        tmp_path / "good",
        {
            "tests/_vcf_cli_helpers.py": verified_helper,
            "tests/test_reads_cached.py": (
                "import pytest\n"
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "def test_r(monkeypatch):\n"
                "    install_cached_build_parser(monkeypatch)\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_reads_ctx_cached.py": (
                "import pytest\n"
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "def test_ctx():\n"
                "    with pytest.MonkeyPatch.context() as mp:\n"
                "        install_cached_build_parser(mp)\n"
                '        fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_escaped_installer.py": (
                "from tests._vcf_cli_helpers import install_cached_build_parser\n"
                "HELPER = install_cached_build_parser\n"
            ),
            "tests/test_fake_monkeypatch_double.py": (
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "class _FakeMP:\n"
                "    def setattr(self, obj, name, fn):\n"
                "        fn()\n"
                "def test_double():\n"
                "    install_cached_build_parser(_FakeMP())\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_rebound_monkeypatch.py": (
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "def test_rebound(monkeypatch):\n"
                "    monkeypatch = object()\n"
                "    install_cached_build_parser(monkeypatch)\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_default_monkeypatch.py": (
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "def test_default(monkeypatch=None):\n"
                "    install_cached_build_parser(monkeypatch)\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_helper_monkeypatch.py": (
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                "def _helper(monkeypatch):\n"
                "    install_cached_build_parser(monkeypatch)\n"
                "def test_via_helper():\n"
                "    _helper(object())\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_aliased_fixture_monkeypatch.py": (
                "import pytest\n"
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                '@pytest.fixture(name="monkeypatch")\n'
                "def fake_patch():\n"
                "    return object()\n"
                "def test_aliased(monkeypatch):\n"
                "    install_cached_build_parser(monkeypatch)\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
            "tests/test_dynamic_fixture_name_monkeypatch.py": (
                "import pytest\n"
                "from tests._vcf_cli_helpers import (\n"
                "    fast_run_wgsextract,\n"
                "    install_cached_build_parser,\n"
                ")\n"
                'FIXTURE_NAME = "monkeypatch"\n'
                "@pytest.fixture(name=FIXTURE_NAME)\n"
                "def dyn_patch():\n"
                "    return object()\n"
                "def test_dyn(monkeypatch):\n"
                "    install_cached_build_parser(monkeypatch)\n"
                '    fast_run_wgsextract("reads", "align")\n'
            ),
        },
    )
    assert import_graph(root).lazy_cli_verified
    assert select_tests([f"{app}/commands/vcf.py"], repository=root) == [
        "tests/test_aliased_fixture_monkeypatch.py",
        "tests/test_default_monkeypatch.py",
        "tests/test_dynamic_fixture_name_monkeypatch.py",
        "tests/test_escaped_installer.py",
        "tests/test_fake_monkeypatch_double.py",
        "tests/test_helper_monkeypatch.py",
        "tests/test_rebound_monkeypatch.py",
    ]
    assert select_tests([f"{app}/commands/reads.py"], repository=root) == [
        "tests/test_aliased_fixture_monkeypatch.py",
        "tests/test_default_monkeypatch.py",
        "tests/test_dynamic_fixture_name_monkeypatch.py",
        "tests/test_escaped_installer.py",
        "tests/test_fake_monkeypatch_double.py",
        "tests/test_helper_monkeypatch.py",
        "tests/test_reads_cached.py",
        "tests/test_reads_ctx_cached.py",
        "tests/test_rebound_monkeypatch.py",
    ]

    # An ancestor conftest.py aliasing `monkeypatch` via @pytest.fixture(name="monkeypatch"),
    # imported alias @fx(name="monkeypatch"), or @fx(**kwargs) must fail closed.
    for cf_name, cf_src in (
        (
            "conftest_alias",
            (
                "import pytest\n"
                '@pytest.fixture(name="monkeypatch")\n'
                "def fake_patch():\n"
                "    return object()\n"
            ),
        ),
        (
            "conftest_imported_fx_name",
            (
                "from pytest import fixture as fx\n"
                '@fx(name="monkeypatch")\n'
                "def fake_patch():\n"
                "    return object()\n"
            ),
        ),
        (
            "conftest_imported_fx_kwargs",
            (
                "from _pytest.fixtures import fixture as fx\n"
                'OPTS = {"name": "monkeypatch"}\n'
                "@fx(**OPTS)\n"
                "def fake_patch():\n"
                "    return object()\n"
            ),
        ),
    ):
        root_conftest, app_cf = _lazy_cli_repo(
            tmp_path / cf_name,
            {
                "tests/_vcf_cli_helpers.py": verified_helper,
                "tests/conftest.py": cf_src,
                "tests/test_reads_cached.py": (
                    "import pytest\n"
                    "from tests._vcf_cli_helpers import (\n"
                    "    fast_run_wgsextract,\n"
                    "    install_cached_build_parser,\n"
                    ")\n"
                    "def test_r(monkeypatch):\n"
                    "    install_cached_build_parser(monkeypatch)\n"
                    '    fast_run_wgsextract("reads", "align")\n'
                ),
            },
        )
        assert select_tests(
            [f"{app_cf}/commands/vcf.py"], repository=root_conftest
        ) == ["tests/test_reads_cached.py"], cf_name

    # Drifted install_cached_build_parser (forces eager) must disable lazy CLI narrowing.
    drifted_helper = verified_helper.replace(
        "return cached_lazy_parser() if lazy else cached_eager_parser()",
        "return cached_eager_parser()",
    )
    root_drift, _ = _lazy_cli_repo(
        tmp_path / "drift",
        {"tests/_vcf_cli_helpers.py": drifted_helper},
    )
    assert not import_graph(root_drift).lazy_cli_verified


@pytest.mark.parametrize(
    ("case_name", "mutate"),
    [
        (
            "rebind_cached_lazy_to_eager",
            lambda src: src + "\ncached_lazy_parser = cached_eager_parser\n",
        ),
        (
            "wildcard_import",
            lambda src: src + "\nfrom other_helpers import *\n",
        ),
        (
            "unverified_decorator",
            lambda src: src.replace(
                "@functools.lru_cache(maxsize=8)",
                "@custom_wrapper",
            ),
        ),
        (
            "dead_import_after_return",
            lambda src: src.replace(
                "    return _real_build_parser()(lazy=lazy)\n",
                "    return _real_build_parser()(lazy=lazy)\n    from wgsextract_cli.cli import parser as _unused\n",
            ),
        ),
        (
            "unverified_other_build_parser",
            lambda src: src.replace(
                "    return _real_build_parser()(lazy=lazy)\n",
                "    return other.build_parser(lazy=lazy)\n",
            ),
        ),
        (
            "partial_arg_binding",
            lambda src: src.replace(
                "    return _cached_parser_for((), (), True)\n",
                "    return _cached_parser_for((), True)\n",
            ),
        ),
        (
            "executable_param_default",
            lambda src: src.replace(
                "def _cached_parser_for(snapshot, command_names, lazy):\n",
                "def _cached_parser_for(snapshot, command_names, lazy=other.build_parser()):\n",
            ),
        ),
    ],
)
def test_2606_hardened_vcf_cli_helpers_rejects_drift_and_selects_unrelated_registration(
    tmp_path: Path, case_name: str, mutate: object
) -> None:
    """Any _vcf_cli_helpers tamper disables narrowing so fast_run_wgsextract fails open."""
    verified_helper = (
        "import functools\n"
        "@functools.lru_cache(maxsize=8)\n"
        "def _cached_parser_for(snapshot, command_names, lazy):\n"
        "    del snapshot, command_names\n"
        "    return _real_build_parser()(lazy=lazy)\n"
        "@functools.cache\n"
        "def _real_build_parser():\n"
        "    from wgsextract_cli.cli import parser as cli_parser\n"
        "    return cli_parser.build_parser\n"
        "def cached_lazy_parser():\n"
        "    return _cached_parser_for((), (), True)\n"
        "def cached_eager_parser():\n"
        "    return _cached_parser_for((), (), False)\n"
        "def fast_run_wgsextract(*argv):\n"
        "    from wgsextract_cli.cli.parser import parse_args\n"
        "    args, _ = parse_args(*cached_lazy_parser(), list(argv))\n"
        "    args.func(args)\n"
        "def fast_parse_and_dispatch(argv):\n"
        "    from wgsextract_cli.cli.parser import parse_args\n"
        "    args, explicit = parse_args(*cached_lazy_parser(), list(argv))\n"
        "    args.func(args)\n"
    )
    tampered = mutate(verified_helper)  # type: ignore[operator]
    root, app = _lazy_cli_repo(
        tmp_path / case_name,
        {
            "tests/_vcf_cli_helpers.py": tampered,
            "tests/test_reads_only.py": (
                "from tests._vcf_cli_helpers import fast_run_wgsextract\n"
                'def test_r(): fast_run_wgsextract("reads", "align")\n'
            ),
        },
    )
    assert not import_graph(root).lazy_cli_verified
    assert "tests/test_reads_only.py" in select_tests(
        [f"{app}/cli/registration/vcf.py"], repository=root
    )


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/reads/align.py",
        "src/wgsextract_cli/commands/tools/manage.py",
        "src/wgsextract_cli/commands/tools/_status.py",
        "src/wgsextract_cli/commands/dev/benchmark/machine.py",
        "src/wgsextract_cli/api/_specs/call_clair3_onnx.py",
        "src/wgsextract_cli/api/_specs/tools_model_clair3_onnx.py",
        "src/wgsextract_cli/api/_specs/_clair3_onnx_common.py",
        "src/wgsextract_cli/commands/_clair3_onnx_common.py",
        "src/wgsextract_cli/commands/call/clair3_onnx.py",
        "src/wgsextract_cli/commands/tools/model_clair3_onnx.py",
    ],
)
def test_2836_task_named_platform_modules_retain_arm64_routing(path: str) -> None:
    assert arm64_platform_relevant([path])
    lanes = os_selection([path], ["tests/test_table_writer.py"], cli=True)
    assert lanes["arm64"] == ["tests/test_table_writer.py"]


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/reads/repair.py",
        "src/wgsextract_cli/commands/vcf/repair_ftdna.py",
        "src/wgsextract_cli/commands/vcf/_ftdna.py",
        "src/wgsextract_cli/commands/_repair_common.py",
    ],
)
def test_2836_split_repair_runners_retain_cli_and_api_test_dependencies(
    path: str,
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert {"tests/test_repair_file_mode.py", "tests/test_repair_ftdna.py"} <= set(
        selected
    )


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/report/make.py",
            "tests/test_personal_report.py",
        ),
        (
            "src/wgsextract_cli/commands/report/diff.py",
            "tests/test_release_recheck_delta.py",
        ),
        (
            "src/wgsextract_cli/commands/report/hirisplex.py",
            "tests/test_extract_hirisplex.py",
        ),
    ],
)
def test_2836_report_task_modules_retain_cli_and_api_test_dependencies(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert {behavior_test, "tests/test_report_task_modules.py"} <= set(selected)


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/_clair3_onnx_common.py",
        "src/wgsextract_cli/commands/call/clair3_onnx.py",
        "src/wgsextract_cli/commands/tools/model_clair3_onnx.py",
    ],
)
def test_2836_clair3_onnx_task_modules_retain_cli_and_api_test_dependencies(
    path: str,
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert {
        "tests/test_clair3_onnx.py",
        "tests/test_clair3_onnx_task_modules.py",
    } <= set(selected)


@pytest.mark.parametrize(
    "path",
    [
        "scripts/gen_go_responses.py",
        "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json",
        "daemon/internal/jobs/responses_generated.go",
        "daemon/internal/library/responses_generated.go",
        "daemon/internal/server/responses_generated.go",
    ],
)
def test_2839_go_response_inputs_select_model_freshness(path: str) -> None:
    selected = select_tests([path])
    assert selected == "all" or "tests/test_go_response_models.py" in selected


def test_2841_local_selection_includes_all_worktree_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """just check must see work not yet committed, including new test modules."""
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.org"], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], check=True)
    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("committed", "staged", "unstaged", "unrelated"):
        (tests / f"test_{name}.py").write_text(
            "def test_case(): pass\n", encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-qm", "base"], check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    (tests / "test_committed.py").write_text(
        "def test_changed(): pass\n", encoding="utf-8"
    )
    subprocess.run(["git", "commit", "-qam", "topic"], check=True)
    for name in ("staged", "unstaged", "untracked"):
        (tests / f"test_{name}.py").write_text(
            "def test_changed(): pass\n", encoding="utf-8"
        )
    subprocess.run(["git", "add", "tests/test_staged.py"], check=True)
    selected = ci_run_tests.local_test_selection(base)
    assert {
        f"tests/test_{name}.py"
        for name in ("committed", "staged", "unstaged", "untracked")
    } == set(json.loads(selected))
    # Unknown non-Python inputs must retain the selector's full fallback.
    (tmp_path / "unknown.setting").write_text("changed", encoding="utf-8")
    assert ci_run_tests.local_test_selection(base) == "all"


def test_2841_local_check_and_test_ci_use_selected_logical_workers() -> None:
    import tomllib

    tasks = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))["feature"][
        "dev"
    ]["tasks"]
    # contract: logical CPUs and loadgroup preserve CI worker/group behavior.
    assert "-n logical --dist loadgroup" in tasks["test-ci"]
    check = (
        (ROOT / "justfile")
        .read_text(encoding="utf-8")
        .split("check: fmt lint typecheck\n", 1)[1]
        .split("\n\n", 1)[0]
    )
    assert "ci_run_tests.py --diff-base origin/main" in check


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("native/upstream.toml", "tests/test_ci_native_upstream.py"),
        ("scripts/site_source_validation.py", "tests/test_ci_site_sources.py"),
    ],
)
def test_2841_local_selection_includes_explicit_ci_routes(
    path: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(ROOT)
    outputs = iter(["base", f"{path}\0".encode(), b""])
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_kw: next(outputs))
    selected = ci_run_tests.local_test_selection("origin/main")
    assert selected != "all"
    assert expected in json.loads(selected)


@pytest.mark.parametrize(
    "path",
    [
        "gui/tools/tasks.py",
        "gui/tools/precheck.py",
        "gui/next/scripts/run-unit-tests.mjs",
        "gui/app/scripts/node-test-runtime.json",
        "gui/app/scripts/test-workers.mjs",
        "gui/next/package.json",
    ],
)
def test_3271_read_set_chain_inputs_select_workflow_paths(path: str) -> None:
    selected = select_tests([path])
    assert selected != "all"
    assert "tests/test_workflow_paths.py" in selected
    if path == "gui/next/package.json":
        assert "tests/test_ci_test_timeouts.py" in selected


@pytest.mark.parametrize("selection", ["all", '["tests/test_smoke_real_full.py"]'])
def test_2841_local_run_retains_local_task_exclusions(
    selection: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local checks retain synthetic regressions and work without existing outputs."""
    root = repository(tmp_path, {"tests/test_smoke_real_full.py": ""})
    monkeypatch.chdir(root)
    assert not (root / "out").exists()
    monkeypatch.setattr(ci_run_tests, "local_test_selection", lambda _base: selection)
    monkeypatch.setattr(sys, "argv", ["ci_run_tests.py", "--diff-base", "origin/main"])
    commands: list[list[str]] = []

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        assert (root / "out").is_dir()
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(ci_run_tests.subprocess, "run", run)
    with pytest.raises(SystemExit) as result:
        ci_run_tests.main()
    assert result.value.code == 0
    (command,) = commands
    # contract: local checks dispatch to the original test task, not test-ci.
    assert command[:4] == ["pixi", "run", "--no-install", "test"]
    assert command[4:8] == ["-n", "logical", "--dist", "loadgroup"]
    assert "--basetemp=out/pytest-tmp" in command
    assert "--junitxml=out/pytest.xml" in command
    if selection != "all":
        assert command[-1] == "tests/test_smoke_real_full.py"
    assert ci_run_tests.test_targets('["tests/test_smoke_real_full.py"]') == []
    assert ci_run_tests.test_targets(
        '["tests/test_smoke_real_full.py"]', task_name="test"
    ) == ["tests/test_smoke_real_full.py"]


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/dev/benchmark/runner.py",
        "src/wgsextract_cli/commands/dev/benchmark/_subprocess.py",
        "src/wgsextract_cli/commands/dev/benchmark/datasets.py",
    ],
)
def test_2836_dev_benchmark_modules_retain_cli_and_api_test_dependencies(
    path: str,
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert {
        "tests/test_benchmark.py",
        "tests/test_benchmark_modules.py",
        "tests/test_dev_benchmark_task_modules.py",
    } <= set(selected)


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/api/_specs/reads/extract.py",
            "tests/test_extract_commands.py",
        ),
        (
            "src/wgsextract_cli/api/_specs/_extract_common.py",
            "tests/test_extract_commands.py",
        ),
        ("src/wgsextract_cli/api/_specs/call.py", "tests/test_extract_commands.py"),
        ("src/wgsextract_cli/api/_specs/call_variants.py", "tests/test_vcf_callers.py"),
        ("src/wgsextract_cli/api/_specs/call_variants.py", "tests/test_imputation.py"),
        ("src/wgsextract_cli/api/_specs/annotate.py", "tests/test_vcf_annotations.py"),
        ("src/wgsextract_cli/api/_specs/annotate.py", "tests/test_vcf_chain.py"),
        ("src/wgsextract_cli/api/_specs/consensus.py", "tests/test_vcf_consensus.py"),
        (
            "src/wgsextract_cli/api/_specs/call_clair3_onnx.py",
            "tests/test_clair3_onnx.py",
        ),
        (
            "src/wgsextract_cli/api/_specs/consensus.py",
            "tests/test_extract_commands.py",
        ),
        (
            "src/wgsextract_cli/api/_specs/tools_model_clair3_onnx.py",
            "tests/test_clair3_onnx.py",
        ),
        (
            "src/wgsextract_cli/api/_specs/_clair3_onnx_common.py",
            "tests/test_clair3_onnx.py",
        ),
    ],
)
def test_2836_task_parameter_modules_retain_behavior_dependencies(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert behavior_test in selected


@pytest.mark.parametrize(
    ("path", "expected_test"),
    [
        (
            "src/wgsextract_cli/commands/_extract_common.py",
            "tests/test_extract_commands.py",
        ),
        (
            "src/wgsextract_cli/commands/reads/extract.py",
            "tests/test_extract_commands.py",
        ),
        ("src/wgsextract_cli/commands/reads/region.py", "tests/test_extract_region.py"),
        (
            "src/wgsextract_cli/commands/reads/_ybrowse.py",
            "tests/test_extract_region.py",
        ),
        ("src/wgsextract_cli/commands/reads/_yfull.py", "tests/test_wes_yfull.py"),
        ("src/wgsextract_cli/commands/reads/_poz.py", "tests/test_extract_poz.py"),
        (
            "src/wgsextract_cli/commands/reads/_locus.py",
            "tests/test_extract_commands.py",
        ),
        (
            "src/wgsextract_cli/commands/call/extract.py",
            "tests/test_extract_commands.py",
        ),
        (
            "src/wgsextract_cli/commands/consensus/mt.py",
            "tests/test_extract_commands.py",
        ),
    ],
)
def test_2836_extraction_task_modules_select_real_consumers(
    path: str, expected_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert selected != "all"
    assert expected_test in selected


@pytest.mark.parametrize(
    ("path", "expected_test"),
    [
        (
            "src/wgsextract_cli/commands/inspect/__init__.py",
            "tests/test_raw_cfasta_info.py",
        ),
        ("src/wgsextract_cli/commands/inspect/runner.py", "tests/test_info.py"),
        (
            "src/wgsextract_cli/commands/inspect/metrics.py",
            "tests/test_info_metrics.py",
        ),
        ("src/wgsextract_cli/commands/inspect/fastq.py", "tests/test_fastq_info.py"),
        (
            "src/wgsextract_cli/commands/inspect/cfasta.py",
            "tests/test_raw_cfasta_info.py",
        ),
        ("src/wgsextract_cli/commands/qc/coverage.py", "tests/test_info.py"),
        ("src/wgsextract_cli/commands/qc/bins.py", "tests/test_info_bins.py"),
        ("src/wgsextract_cli/commands/qc/targets.py", "tests/test_info_targets.py"),
    ],
)
def test_2836_inspect_and_coverage_task_modules_select_real_consumers(
    path: str, expected_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert selected != "all"
    assert expected_test in selected


@pytest.mark.parametrize(
    ("path", "expected_test"),
    [
        (
            "src/wgsextract_cli/commands/microarray/make.py",
            "tests/test_microarray_aadr.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/identify.py",
            "tests/test_microarray_revisions.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/compare.py",
            "tests/test_microarray_compare.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/merge.py",
            "tests/test_microarray_merge.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/liftover.py",
            "tests/test_microarray_liftover.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/to_vcf.py",
            "tests/test_microarray_to_vcf.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/chm13.py",
            "tests/test_microarray_chm13.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/combined.py",
            "tests/test_microarray_pr43_regressions.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/outputs.py",
            "tests/test_microarray_23andme_v2.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/reuse.py",
            "tests/test_microarray_reuse.py",
        ),
        (
            "src/wgsextract_cli/commands/microarray/vcf.py",
            "tests/test_microarray_streaming.py",
        ),
        ("src/wgsextract_cli/commands/lookup/variant.py", "tests/test_lookup.py"),
        ("src/wgsextract_cli/commands/lookup/gene.py", "tests/test_info_gene.py"),
    ],
)
def test_2836_microarray_and_lookup_task_modules_select_real_consumers(
    path: str, expected_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert selected != "all"
    assert expected_test in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        ("src/wgsextract_cli/commands/call/gatk.py", "tests/test_vcf_callers.py"),
        ("src/wgsextract_cli/commands/call/freebayes.py", "tests/test_vcf_callers.py"),
        ("src/wgsextract_cli/commands/call/gatk.py", "tests/test_rgatk.py"),
        (
            "src/wgsextract_cli/commands/call/gatk_scatter.py",
            "tests/test_gatk_scatter.py",
        ),
        (
            "src/wgsextract_cli/commands/call/_gatk_gather.py",
            "tests/test_gatk_scatter.py",
        ),
        ("src/wgsextract_cli/commands/call/gatk_scatter.py", "tests/test_run_log.py"),
    ],
)
def test_2836_gatk_freebayes_task_modules_retain_behavior_dependencies(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path])
    assert isinstance(selected, list)
    assert behavior_test in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        ("src/wgsextract_cli/api/_server_reads.py", "tests/test_import_layers.py"),
        (
            "src/wgsextract_cli/api/_specs/_server_reads.py",
            "tests/test_bam_digest.py",
        ),
    ],
)
def test_2836_private_server_read_modules_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/data_resources/vep.py",
            "tests/test_vep_resources.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/vep.py",
            "tests/test_vep_run.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/vep.py",
            "tests/test_vcf_commands.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/vep_rs_cache.py",
            "tests/test_vep_rs.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/vep_rs_cache.py",
            "tests/test_data_recovery_hints.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/vep_rs_cache.py",
            "tests/test_online_only_reference_checksums.py",
        ),
    ],
)
def test_2836_vep_data_resource_modules_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/data_resources/acmg_data.py",
            "tests/test_ref_acmg_data.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/cytobands.py",
            "tests/test_cytobands.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/gtex.py",
            "tests/test_gtex.py",
        ),
        (
            "src/wgsextract_cli/commands/data_resources/regulatory.py",
            "tests/test_regulatory.py",
        ),
    ],
)
def test_2836_reference_dataset_modules_select_behavior_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        ("src/wgsextract_cli/commands/call/clair3.py", "tests/test_clair3.py"),
        (
            "src/wgsextract_cli/commands/call/clair3_models.py",
            "tests/test_online_only_reference_checksums.py",
        ),
        (
            "src/wgsextract_cli/commands/call/clair3_runtime.py",
            "tests/test_clair3_mps.py",
        ),
        (
            "src/wgsextract_cli/commands/call/clair3_readiness.py",
            "tests/test_deps_ready_callers.py",
        ),
    ],
)
def test_2836_clair3_task_modules_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected
    assert arm64_platform_relevant([path])


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/call/deepvariant.py",
            "tests/test_deepvariant.py",
        ),
        (
            "src/wgsextract_cli/commands/call/deepvariant_pipeline/models.py",
            "tests/test_deepvariant_gpu.py",
        ),
        (
            "src/wgsextract_cli/commands/call/deepvariant_pipeline/resources.py",
            "tests/test_deepvariant_execution.py",
        ),
        (
            "src/wgsextract_cli/commands/call/deepvariant_readiness.py",
            "tests/test_deps_ready_callers.py",
        ),
        (
            "src/wgsextract_cli/commands/call/deepvariant_pipeline/stages.py",
            "tests/test_deepvariant_execution.py",
        ),
    ],
)
def test_2836_deepvariant_task_modules_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected
    assert arm64_platform_relevant([path])


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        ("src/wgsextract_cli/commands/tools/needs.py", "tests/test_ref_needs.py"),
        ("src/wgsextract_cli/commands/tools/needs.py", "tests/test_vcf_chain.py"),
        ("src/wgsextract_cli/commands/tools/needs.py", "tests/test_gtex.py"),
        (
            "src/wgsextract_cli/commands/data_resources/recheck.py",
            "tests/test_release_recheck_delta.py",
        ),
    ],
)
def test_2836_needs_recheck_task_modules_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    ("path", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/call/contig_calling.py",
            "tests/test_contig_calling.py",
        ),
        (
            "src/wgsextract_cli/commands/call/contig_calling.py",
            "tests/test_genotype_qc.py",
        ),
        (
            "src/wgsextract_cli/commands/call/call_cleanup.py",
            "tests/test_vcf_callers.py",
        ),
        (
            "src/wgsextract_cli/commands/call/call_cleanup.py",
            "tests/test_contig_calling.py",
        ),
    ],
)
def test_2836_bcftools_helpers_select_real_consumers(
    path: str, behavior_test: str
) -> None:
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


def test_2836_reference_genome_split_selects_command_and_pickle_consumers() -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/ref/genomes.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert {
        "tests/test_ref_commands.py",
        "tests/test_logic.py",
        "tests/test_reference_processing.py",
        "tests/test_online_only_planning.py",
        "tests/test_online_only_reference_checksums.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    } <= set(selected)


@pytest.mark.parametrize(
    "behavior_test",
    ["tests/test_ref_test_genome.py", "tests/test_examples_genome_config.py"],
)
def test_2836_library_test_genome_module_selects_real_consumers(
    behavior_test: str,
) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/library/mini_genome.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    "behavior_test",
    ["tests/test_vcf_bigwig_scores.py", "tests/test_annotator_fasta_build_checks.py"],
)
def test_2836_annotation_bigwig_scores_module_selects_real_consumers(
    behavior_test: str,
) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/annotate/bigwig_scores.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    "behavior_test",
    [
        "tests/test_missing_reference_library.py",
        "tests/test_online_only_reference_checksums.py",
        "tests/test_use_type_policy.py",
        "tests/test_ref_commands.py",
        "tests/test_ref_library_deletes.py",
    ],
)
def test_2836_library_dataset_module_selects_real_consumers(behavior_test: str) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/data_resources/datasets.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    ("source", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/ref/status_runner.py",
            "tests/test_ref_status.py",
        ),
        ("src/wgsextract_cli/commands/ref/status_runner.py", "tests/test_api.py"),
        (
            "src/wgsextract_cli/commands/data_resources/status.py",
            "tests/test_mitoleaf.py",
        ),
        (
            "src/wgsextract_cli/commands/ref/library_status.py",
            "tests/test_ref_status.py",
        ),
        ("src/wgsextract_cli/commands/ref/library_status.py", "tests/test_dbsnp.py"),
        (
            "src/wgsextract_cli/commands/ref/library_status.py",
            "tests/test_online_only_reference_checksums.py",
        ),
    ],
)
def test_2836_status_modules_select_real_consumers(
    source: str, behavior_test: str
) -> None:
    selected = select_tests([source], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    "expected",
    [
        "tests/test_annotator_fasta_build_checks.py",
        "tests/test_resource_ref_mismatch.py",
        "tests/test_vcf_bigwig_scores.py",
        "tests/test_clinvar_matching.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    ],
)
def test_2836_annotation_resource_ref_check_selects_consumers(expected: str) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/annotate/resource_ref_check.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert expected in selected


@pytest.mark.parametrize(
    ("source", "behavior_test"),
    [
        (
            "src/wgsextract_cli/commands/annotate/annotation_helpers.py",
            "tests/test_vcf_annotations.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/annotation_helpers.py",
            "tests/test_vcf_bcf_inputs.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/annotation_helpers.py",
            "tests/test_prepared_input_identity.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/annotation_helpers.py",
            "tests/test_online_only_reference_checksums.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/annotation_helpers.py",
            "tests/test_vcf_acmg.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching.py",
            "tests/test_clinvar_matching.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching.py",
            "tests/test_resource_ref_mismatch.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching.py",
            "tests/test_annotator_fasta_build_checks.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching.py",
            "tests/test_vcf_annotations.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching.py",
            "tests/test_analyze_workflows.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching_tables.py",
            "tests/test_resource_ref_mismatch.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/matching_tables.py",
            "tests/test_clinvar_matching.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/resource_cache.py",
            "tests/test_clinvar_review_regressions.py",
        ),
        (
            "src/wgsextract_cli/commands/annotate/resource_cache.py",
            "tests/test_prepared_input_identity.py",
        ),
    ],
)
def test_2836_annotation_matching_modules_select_consumers(
    source: str, behavior_test: str
) -> None:
    selected = select_tests([source], repository=ROOT)
    assert isinstance(selected, list)
    assert behavior_test in selected
    assert "tests/test_task_parameter_pickle_compatibility.py" in selected


@pytest.mark.parametrize(
    "source",
    [
        "src/wgsextract_cli/commands/dev/fake_data_cmd.py",
        "src/wgsextract_cli/commands/dev/fake_data.py",
        "src/wgsextract_cli/commands/dev/bam_writer.py",
    ],
)
@pytest.mark.parametrize(
    "expected",
    [
        "tests/test_fake_data_generation.py",
        "tests/test_fast_fake_bam.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    ],
)
def test_2836_synthetic_data_modules_select_consumers(
    source: str, expected: str
) -> None:
    selected = select_tests([source], repository=ROOT)
    assert isinstance(selected, list)
    assert expected in selected


@pytest.mark.parametrize(
    "source",
    [
        "src/wgsextract_cli/commands/dev/fake_data.py",
        "src/wgsextract_cli/commands/dev/bam_writer.py",
    ],
)
def test_2836_synthetic_data_helpers_select_lineage(source: str) -> None:
    selected = select_tests([source], repository=ROOT)
    assert isinstance(selected, list)
    assert "tests/test_lineage_microarray_cleanup.py" in selected


@pytest.mark.parametrize(
    "expected",
    [
        "tests/test_vcf_info.py",
        "tests/test_inspect_task_modules.py",
        "tests/test_file_origin_detection.py",
        "tests/test_api.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    ],
)
def test_2836_inspect_vcf_selects_consumers(expected: str) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/inspect/vcf.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert expected in selected


@pytest.mark.parametrize(
    "expected",
    [
        "tests/test_vcf_info.py",
        "tests/test_qc_commands.py",
        "tests/test_online_only_approvals.py",
        "tests/test_api.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    ],
)
def test_2836_vcf_qc_engines_select_consumers(expected: str) -> None:
    selected = select_tests(
        ["src/wgsextract_cli/commands/qc/vcf_tools.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    assert expected in selected


def test_dispatch_import_verifier_constants_are_not_runtime_imports() -> None:
    edges = import_graph().edges["scripts._ci_select_verifiers"]
    package = "wgsextract_cli"
    assert f"{package}.cli.parser" not in edges
    assert f"{package}.cli.dispatch" not in edges


@pytest.mark.parametrize(
    "path",
    [
        "native/bwa/metal_device.mm",
        "native/bwa/extend.metal",
        "native/bench/metal_info.swift",
    ],
)
def test_real_native_apple_paths_keep_macos_in_mixed_pr(path: str) -> None:
    from scripts.ci_test_dependencies import ROOT

    lanes = os_selection(
        [path, "tests/test_table_writer.py"], "all", cli=True, repository=ROOT
    )
    assert lanes["macos"] == "all"


@pytest.mark.parametrize(
    "path",
    [
        "native/bwa/CMakeLists.txt",
        "native/metal-common/CMakeLists.txt",
        "native/bwa/seeding_source.h.in",
        "native/bwa-mem2/kernel_source.h.in",
        "native/bwa-mem3/extension_source.h.in",
    ],
)
def test_real_cmake_and_metal_templates_keep_macos(path: str) -> None:
    from scripts.ci_macos_routes import macos_platform_relevant

    assert (ROOT / path).is_file()
    assert macos_platform_relevant([path], [], repository=ROOT)
    assert os_selection([path], "all", cli=True, repository=ROOT)["macos"] == "all"


@pytest.mark.parametrize(
    "path",
    [
        "native/bwa-mem2/CMakeLists.txt",
        "native/bwa/upstream_seams.cmake",
        "native/bwa/seeding_engine.h",
        "native/bwa/extend_engine.h",
        "native/bwa/rescue_engine.h",
        "native/metal-common/splitter.h",
    ],
)
def test_real_native_metal_and_objc_sources_require_macos(path: str) -> None:
    from scripts.ci_macos_routes import macos_platform_relevant

    assert macos_platform_relevant([path], [], repository=ROOT)


@pytest.mark.parametrize("source", ["metal_backend.mm", "-fobjc-arc"])
def test_native_metal_and_objc_tokens_are_scoped(tmp_path: Path, source: str) -> None:
    from scripts.ci_macos_routes import macos_platform_relevant

    (tmp_path / "native").mkdir()
    (tmp_path / "native/device.h").write_text(source, encoding="utf-8")
    (tmp_path / "portable.h").write_text(source, encoding="utf-8")
    assert macos_platform_relevant(["native/device.h"], [], repository=tmp_path)
    assert not macos_platform_relevant(["portable.h"], [], repository=tmp_path)


@pytest.mark.parametrize("native_patch", ["", "-metal_backend.mm"])
def test_removed_native_signal_is_scanned_only_in_native_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_patch: str
) -> None:
    from scripts import ci_macos_routes

    def diff(command: list[str], **_kwargs: object) -> str:
        return native_patch if "native/" in command else "+metal is a portable label"

    monkeypatch.setattr(ci_macos_routes.subprocess, "check_output", diff)
    assert ci_macos_routes.macos_diff_relevant(
        "base", "head", repository=tmp_path
    ) is bool(native_patch)
