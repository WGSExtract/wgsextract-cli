"""Phase 9 (#2606): repository-wide import-graph guards for remaining core SCC #0 decoupling."""

from __future__ import annotations

from pathlib import Path

from scripts.ci_changes import queue_test_targets
from scripts.ci_select_tests import import_graph, select_tests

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


def test_2606_p9_core_leaf_modules_stay_decoupled() -> None:
    graph = import_graph(ROOT)

    assert graph.edges[PKG_PREFIX + "core._atomic_write"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.paths",
    }
    assert (PKG_PREFIX + "core._atomic_write") in graph.edges[
        PKG_PREFIX + "core.atomic_output"
    ]
    assert graph.edges[PKG_PREFIX + "core._network_mode"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.execution_context",
        PKG_PREFIX + "core.network_options",
    }
    assert (PKG_PREFIX + "core._network_mode") in graph.edges[
        PKG_PREFIX + "core.network_policy"
    ]

    lookup_edges = graph.edges[PKG_PREFIX + "core.ref_library.lookup"]
    for forbidden in (
        "core.network_policy",
        "core.config",
        "core.utils",
        "policy",
    ):
        assert (PKG_PREFIX + forbidden) not in lookup_edges, (
            f"core.ref_library.lookup unexpectedly edges to {forbidden}"
        )

    file_lock_edges = graph.edges[PKG_PREFIX + "core.file_lock"]
    for forbidden in ("core.utils", "core.config", "core.atomic_output"):
        assert (PKG_PREFIX + forbidden) not in file_lock_edges, (
            f"core.file_lock unexpectedly edges to {forbidden}"
        )


def test_2606_p9_broken_scc_back_edges_stay_absent() -> None:
    graph = import_graph(ROOT)
    forbidden_edges = [
        ("core.file_lock", "core.utils"),
        ("core.ref_library.lookup", "core.network_policy"),
        ("core.config", "core.dependencies"),
        ("core.config", "core.remote_input"),
        ("core.config", "core.temp_directory"),
        ("core.config", "core.atomic_output"),
        ("core.users_workspace", "core.atomic_output"),
        ("core.artifacts", "core.results"),
    ]
    violations = [
        f"{src} -> {dst}"
        for src, dst in forbidden_edges
        if (PKG_PREFIX + dst) in graph.edges.get(PKG_PREFIX + src, set())
    ]
    assert not violations, f"Unexpected SCC back-edges restored: {violations}"


def test_2606_p9_freed_modules_stay_outside_config_and_results_sccs() -> None:
    graph = import_graph(ROOT)
    sccs = _tarjan_sccs(graph.edges)
    config_mod = PKG_PREFIX + "core.config"
    config_scc = set(next((comp for comp in sccs if config_mod in comp), ()))

    exited_from_scc0 = (
        "core._atomic_write",
        "core._context_executor",
        "core._interruptible_pipe",
        "core._managed_popen",
        "core._network_mode",
        "core.download_progress",
        "core.execution_context",
        "core.file_lock",
        "core.live_status",
        "core.operation_signals",
        "core.pipeline_status",
        "core.pixi_lock",
        "core.process_registry",
        "core.ref_library.lookup",
        "core.stop",
        "core.users_workspace",
        "core.workspace_activity",
    )
    regressed = [mod for mod in exited_from_scc0 if (PKG_PREFIX + mod) in config_scc]
    assert not regressed, f"Modules re-entered core.config SCC: {regressed}"

    results_mod = PKG_PREFIX + "core.results"
    artifacts_mod = PKG_PREFIX + "core.artifacts"
    assert not any(results_mod in comp and artifacts_mod in comp for comp in sccs), (
        "core.artifacts and core.results re-entered a shared SCC"
    )


def test_2606_p9_guard_included_in_queue_targets_for_core_changes() -> None:
    targets = queue_test_targets(["src/wgsextract_cli/core/config.py"], repository=ROOT)
    assert "tests/test_phase9_core_scc_guard.py" in targets


def test_2606_p9_atomic_write_leaf_selects_config_workspace_and_atomic_tests() -> None:
    selected = select_tests(
        ["src/wgsextract_cli/core/_atomic_write.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    for expected in (
        "tests/test_config_concurrency.py",
        "tests/test_users_workspace.py",
        "tests/test_atomic_safety.py",
    ):
        assert expected in selected, f"Missing expected selector target: {expected}"
