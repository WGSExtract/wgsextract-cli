"""Phase 7 (#2606): guard server preflight/client and command-hub decoupling."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.ci_select_tests import import_graph, select_tests

ROOT = Path(__file__).resolve().parents[1]
PKG_PREFIX = "wgsextract_cli" + "."


def _referenced_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            for alias in node.names:
                found.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith(PKG_PREFIX):
                found.add(node.value)
    return found


def _assert_no_prefix(path: Path, forbidden: tuple[str, ...]) -> None:
    refs = _referenced_modules(path)
    hits = sorted(
        ref
        for ref in refs
        if any(ref == prefix or ref.startswith(prefix + ".") for prefix in forbidden)
    )
    assert not hits, f"{path.relative_to(ROOT)} references forbidden modules: {hits}"


def test_2606_p7_preflight_client_and_validation_stay_decoupled_from_worker_and_ops() -> (
    None
):
    _assert_no_prefix(
        ROOT / "tests/server_preflight_client.py",
        (
            PKG_PREFIX + "server.worker",
            PKG_PREFIX + "server.operations",
            PKG_PREFIX + "commands",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "main",
        ),
    )
    _assert_no_prefix(
        ROOT / "tests/server_contract_validation.py",
        (
            PKG_PREFIX + "server.worker",
            PKG_PREFIX + "server.operations",
            PKG_PREFIX + "commands",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "main",
        ),
    )


def test_2606_p7_worker_change_selects_native_daemon_server_tests() -> None:
    selected = select_tests(["src/wgsextract_cli/server/worker.py"], repository=ROOT)
    assert selected == "all" or {
        "tests/test_server_queries.py",
        "tests/test_server_lookups.py",
        "tests/test_server_contracts.py",
    }.issubset(selected)


def test_2606_p7_command_leaf_helpers_do_not_reach_parent_hubs() -> None:
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/commands/annotate/_chain_metadata.py",
        (
            PKG_PREFIX + "main",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "commands.annotate.chain",
        ),
    )
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/commands/workflow/_results.py",
        (
            PKG_PREFIX + "main",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "commands.workflow._workflows",
            PKG_PREFIX + "commands.annotate.chain",
        ),
    )
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/commands/tools/_status.py",
        (
            PKG_PREFIX + "commands._readiness",
            PKG_PREFIX + "commands.ref.needs",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "main",
        ),
    )
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/commands/dev/benchmark/_subprocess.py",
        (
            PKG_PREFIX + "main",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "commands.dev.benchmark.execution",
        ),
    )

    graph = import_graph(ROOT)
    # #2836 moved these modules; a stale name would make reaches() vacuously empty.
    for module in (
        "api._specs.reads.extract",
        "api._specs.call",
        "api._specs.call_variants",
        "api._specs.annotate",
        "api.vcf_specs.files",
        "api.vcf_specs.shared",
        "api._specs.call_clair3_onnx",
        "api._specs.tools_model_clair3_onnx",
        "api._specs.consensus",
        "api._specs.tools",
        "api._specs.ref",
        "api._specs._ref_library",
        "api._specs._extract_common",
        "api._specs._clair3_onnx_common",
        "commands.microarray.make",
        "commands.microarray.identify",
        "commands.microarray.compare",
        "commands.microarray.merge",
        "commands.microarray.liftover",
        "commands.microarray.to_vcf",
        "commands.microarray.chm13",
        "commands.microarray.combined",
        "commands.microarray.outputs",
        "commands.microarray.reuse",
        "commands.microarray.vcf",
        "commands.lookup.variant",
        "commands.lookup.gene",
        "commands.inspect",
        "commands.inspect.runner",
        "commands.inspect.metrics",
        "commands.qc.coverage",
        "commands.qc.bins",
        "commands.qc.targets",
        "commands._extract_common",
        "commands._extract_helpers",
        "commands.reads.extract",
        "commands.reads.region",
        "commands.reads._ybrowse",
        "commands.reads._yfull",
        "commands.reads._poz",
        "commands.reads._locus",
        "commands.call.extract",
        "commands.call.freebayes",
        "commands.call.gatk",
        "commands.call.gatk_scatter",
        "commands.call._gatk_gather",
        "commands.consensus.mt",
        "commands.workflow._results",
        "commands.workflow._workflows",
        "commands.annotate._chain_metadata",
        "commands.annotate.chain",
        "commands.dev.benchmark._subprocess",
        "commands.dev.benchmark.execution",
        "commands.tools._status",
        "commands._readiness",
        "commands.ref.needs",
    ):
        path = ROOT / "src/wgsextract_cli" / (module.replace(".", "/") + ".py")
        assert path.is_file() or (path.with_suffix("") / "__init__.py").is_file(), (
            module
        )
    assert PKG_PREFIX + "commands.workflow._workflows" not in graph.reaches(
        PKG_PREFIX + "commands.workflow._results"
    )
    assert PKG_PREFIX + "main" not in graph.reaches(
        PKG_PREFIX + "commands.workflow._results"
    )
    assert PKG_PREFIX + "commands.annotate.chain" not in graph.reaches(
        PKG_PREFIX + "commands.annotate._chain_metadata"
    )
    assert PKG_PREFIX + "main" not in graph.reaches(
        PKG_PREFIX + "commands.annotate._chain_metadata"
    )
    assert PKG_PREFIX + "commands.dev.benchmark.execution" not in graph.reaches(
        PKG_PREFIX + "commands.dev.benchmark._subprocess"
    )
    assert PKG_PREFIX + "main" not in graph.reaches(
        PKG_PREFIX + "commands.dev.benchmark._subprocess"
    )
    assert PKG_PREFIX + "commands._readiness" not in graph.reaches(
        PKG_PREFIX + "commands.tools._status"
    )
    assert PKG_PREFIX + "commands.ref.needs" not in graph.reaches(
        PKG_PREFIX + "commands.tools._status"
    )


def test_2606_p7_in_process_harness_requires_explicit_worker_command(
    tmp_path: Path,
) -> None:
    from tests.server_preflight_client import _WorkerHarnessClient

    harness = _WorkerHarnessClient([tmp_path])
    try:
        with pytest.raises(RuntimeError, match="worker_command"):
            harness._admit_and_run(
                "inspect",
                {"params": {"input": str(tmp_path / "a.bam")}},
                allow_online=False,
                digest=None,
                wait=False,
            )
    finally:
        harness.close()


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
    selected = select_tests([path], repository=ROOT)
    assert isinstance(selected, list)
    assert {
        "tests/test_ref_commands.py",
        "tests/test_offline_download_sizes.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    } <= set(selected)
