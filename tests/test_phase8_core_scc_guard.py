"""Phase 8 (#2606): repository-wide import-graph guards for core SCC #0 decoupling."""

from __future__ import annotations

from pathlib import Path

from scripts.ci_changes import queue_test_targets
from scripts.ci_select_tests import import_graph

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
PKG_PREFIX = "wgsextract_cli" + "."


def _tarjan_sccs(edges: dict[str, set[str]]) -> list[list[str]]:
    nodes = sorted(edges)
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in edges.get(node, ()):
            if neighbor not in edges:
                continue
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                sccs.append(sorted(component))

    for node in nodes:
        if node not in indices:
            strongconnect(node)
    sccs.sort(key=lambda comp: (-len(comp), comp[0]))
    return sccs


def test_2606_p8_core_leaf_modules_stay_decoupled() -> None:
    graph = import_graph(ROOT)

    # Pure leaves only edge to their parent package initializers, never siblings.
    assert graph.edges[PKG_PREFIX + "core._bgzf_magic"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
    }
    assert graph.edges[PKG_PREFIX + "core.errors"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
    }
    assert graph.edges[PKG_PREFIX + "core.alignment._host_memory"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.alignment",
    }

    # Resolved selector edges catch relative imports (e.g. `from . import run_log`)
    # and package-prefixed references alike.
    sidecar_edges = graph.edges[PKG_PREFIX + "core.alignment._index_sidecars"]
    for forbidden in (
        "core.alignment.publication",
        "core.alignment.samtools_commands",
        "core.atomic_output",
        "core.utils",
        "core.config",
    ):
        assert (PKG_PREFIX + forbidden) not in sidecar_edges, (
            f"core.alignment._index_sidecars unexpectedly edges to {forbidden}"
        )

    run_log_state_edges = graph.edges[PKG_PREFIX + "core._run_log_state"]
    for forbidden in (
        "core.run_log",
        "core.result_context",
        "core.dependency_checks",
        "core.tool_versions",
        "core.utils",
        "core.config",
        "policy",
    ):
        assert (PKG_PREFIX + forbidden) not in run_log_state_edges, (
            f"core._run_log_state unexpectedly edges to {forbidden}"
        )


def test_2606_p8_broken_scc0_back_edges_stay_absent() -> None:
    graph = import_graph(ROOT)
    forbidden_edges = [
        ("core.alignment.memory", "core.alignment.samtools_commands"),
        ("core.alignment.samtools_commands", "core.alignment.memory"),
        ("core.resource_policy", "core.alignment.memory"),
        ("core.atomic_output", "core.alignment.publication"),
        ("core.atomic_output", "core.temp_directory"),
        ("core.online_only", "core.bgzf"),
        ("core.dependencies", "core.mimalloc"),
        ("core.dependencies", "core.remote_input"),
        ("core.utils", "core.alignment.samtools_commands"),
        ("core.utils", "core.run_log"),
        ("core._context_executor", "core.process_registry"),
        ("core.stop", "core.operation_signals"),
        ("core.cancellable_http", "core.network_policy"),
    ]
    exception_only_modules = (
        "core.alignment.memory",
        "core.atomic_output",
        "core.dataless_io",
        "core.dense_suffix_array",
        "core.dependency_checks",
        "core.managed_binary_catalog",
        "core.mimalloc",
        "core.native_aligners",
        "core.native_support",
        "core.network_policy",
        "core.online_only",
        "core.output_location",
        "core.run_log",
        "core.temp_directory",
    )
    for mod in exception_only_modules:
        forbidden_edges.append((mod, "core.utils"))

    violations = [
        f"{src} -> {dst}"
        for src, dst in forbidden_edges
        if (PKG_PREFIX + dst) in graph.edges.get(PKG_PREFIX + src, set())
    ]
    assert not violations, f"Unexpected SCC #0 back-edges restored: {violations}"


def test_2606_p8_freed_modules_stay_outside_config_scc() -> None:
    graph = import_graph(ROOT)
    sccs = _tarjan_sccs(graph.edges)
    config_mod = PKG_PREFIX + "core.config"
    config_scc = set(next((comp for comp in sccs if config_mod in comp), ()))

    exited_from_scc0 = (
        "core._context_executor",
        "core._interruptible_pipe",
        "core.alignment.memory",
        "core.alignment.publication",
        "core.alignment.samtools_commands",
        "core.bgzf",
        "core.cancellable_http",
        "core.dataless_io",
        "core.dense_suffix_array",
        "core.dependency_checks",
        "core.download_progress",
        "core.execution_context",
        "core.folder_scope",
        "core.live_status",
        "core.mimalloc",
        "core.native_aligners",
        "core.online_only",
        "core.operation_signals",
        "core.output_location",
        "core.pixi_lock",
        "core.read_scope",
        "core.ref_library.metadata_io",
        "core.run_log",
        "core.stop",
        "core.tool_versions",
        "core.windows_no_reparse",
        "core.workspace_activity",
    )
    regressed = [mod for mod in exited_from_scc0 if (PKG_PREFIX + mod) in config_scc]
    assert not regressed, f"Modules re-entered core.config SCC: {regressed}"


def test_2606_p8_guard_included_in_queue_targets_for_core_changes() -> None:
    targets = queue_test_targets(["src/wgsextract_cli/core/utils.py"], repository=ROOT)
    assert "tests/test_phase8_core_scc_guard.py" in targets
