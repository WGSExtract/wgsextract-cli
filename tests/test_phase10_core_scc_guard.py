"""Phase 10 (#2606): repository-wide import-graph guards for core SCC #0 decoupling."""

from __future__ import annotations

from pathlib import Path

from scripts.ci_changes import queue_test_targets
from scripts.ci_select_tests import (
    arm64_platform_relevant,
    import_graph,
    select_tests,
)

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


def test_2606_p10_core_leaf_modules_stay_decoupled() -> None:
    graph = import_graph(ROOT)

    assert graph.edges[PKG_PREFIX + "core._context_state"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
    }
    assert graph.edges[PKG_PREFIX + "core._managed_binary_paths"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.errors",
        PKG_PREFIX + "core.paths",
        PKG_PREFIX + "core.windows_arm64",
    }
    assert graph.edges[PKG_PREFIX + "core._managed_jar_dir"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core._context_state",
        PKG_PREFIX + "core.paths",
        PKG_PREFIX + "core.runtime",
    }
    assert graph.edges[PKG_PREFIX + "core._resource_budget"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.alignment",
        PKG_PREFIX + "core.alignment._host_memory",
        PKG_PREFIX + "core.errors",
        PKG_PREFIX + "core.execution_context",
        PKG_PREFIX + "core.runtime",
        PKG_PREFIX + "core.thread_count",
    }
    assert graph.edges[PKG_PREFIX + "core.tool_commands"] == {
        "wgsextract_cli",
        PKG_PREFIX + "core",
        PKG_PREFIX + "core.paths",
        PKG_PREFIX + "core.runtime",
    }

    for mod, forbidden_list in (
        (
            "core.dependencies",
            ("core.config", "core.managed_binary_catalog", "policy"),
        ),
        (
            "core.progress",
            ("core.result_context", "core.docs_links", "core.config", "policy"),
        ),
        (
            "core.resource_policy",
            ("core.result_context", "core.docs_links", "policy"),
        ),
        (
            "core.pixi_tools",
            (
                "core.managed_binary_catalog",
                "core.dependencies",
                "core.config",
                "policy",
            ),
        ),
    ):
        edges = graph.edges[PKG_PREFIX + mod]
        for forbidden in forbidden_list:
            assert (PKG_PREFIX + forbidden) not in edges, (
                f"{mod} unexpectedly edges to {forbidden}"
            )


def test_2606_p10_broken_scc_back_edges_stay_absent() -> None:
    graph = import_graph(ROOT)
    forbidden_edges = [
        ("core.dependencies", "core.config"),
        ("core._managed_jar_dir", "core.config"),
        ("core.managed_binary_catalog", "core.dependencies"),
        ("core.dependencies", "core.managed_binary_catalog"),
        ("core.pixi_tools", "core.managed_binary_catalog"),
        ("core.utils", "core.pixi_tools"),
        ("core.utils", "core.resource_policy"),
        ("core.progress", "core.result_context"),
        ("core.resource_policy", "core.result_context"),
        # Nearly every command reaches these four, so they use the narrower
        # core._resource_budget or core._compression_threads.
        ("core.alignment.samtools_commands", "core.resource_policy"),
        ("core.bgzf", "core.resource_policy"),
        ("core.conversion_verification", "core.resource_policy"),
        ("core.staged_alignment", "core.resource_policy"),
        ("core.sample_context", "core.genome_library"),
        ("core.sample_workspace", "core.genome_library"),
        ("core.vcf_samples", "core.genome_library"),
    ]
    violations = [
        f"{src} -> {dst}"
        for src, dst in forbidden_edges
        if (PKG_PREFIX + dst) in graph.edges.get(PKG_PREFIX + src, set())
    ]
    assert not violations, f"Unexpected SCC back-edges restored: {violations}"


def test_genome_config_consumers_cannot_reach_genome_library() -> None:
    graph = import_graph(ROOT)
    for consumer in ("sample_context", "sample_workspace", "vcf_samples"):
        reached = graph.reaches(PKG_PREFIX + "core." + consumer, imports_only=True)
        assert PKG_PREFIX + "core.genome_library" not in reached, consumer


def test_genome_config_edit_selects_reader_and_identity_tests() -> None:
    selected = select_tests(
        ["src/wgsextract_cli/core/genome_config.py"], repository=ROOT
    )
    assert isinstance(selected, list)
    for expected in (
        "tests/test_genome_library_resolution.py",
        "tests/test_sample_workspace.py",
        "tests/test_clinvar_matching.py",
        "tests/test_info_gene.py",
        "tests/test_vcf_chain.py",
    ):
        assert expected in selected, expected


def test_powershell_qualification_selects_real_cli_library_dependencies() -> None:
    missing = []
    for path in (
        "src/wgsextract_cli/core/genome_library.py",
        "src/wgsextract_cli/core/mygenomes/outputs.py",
    ):
        selected = select_tests([path], repository=ROOT)
        assert isinstance(selected, list)
        if "tests/test_qualify_30x.py" not in selected:
            missing.append(path)
    assert not missing, missing


def test_conftest_cleanup_cannot_reach_microarray_template_dependencies() -> None:
    graph = import_graph(ROOT)
    reached = graph.reaches("tests.conftest")
    forbidden = {
        "tests.microarray_template_cache",
        PKG_PREFIX + "core.microarray.revisions",
    }
    assert not (reached & forbidden), sorted(reached & forbidden)


def test_microarray_template_cache_edit_selects_its_consumers() -> None:
    selected = select_tests(["tests/microarray_template_cache.py"], repository=ROOT)
    assert isinstance(selected, list)
    for expected in (
        "tests/test_microarray_template_cache.py",
        "tests/test_microarray_revisions.py",
        "tests/test_qc_segments_raw.py",
        "tests/test_microarray_compare.py",
    ):
        assert expected in selected, expected


def test_2606_p10_config_scc_bound_and_freed_modules_acyclic() -> None:
    graph = import_graph(ROOT)
    sccs = _tarjan_sccs(graph.edges)
    config_mod = PKG_PREFIX + "core.config"
    config_scc = set(next((comp for comp in sccs if config_mod in comp), ()))

    # Phase 10 cuts the core.config SCC in half (18 -> 9) without touching policy/.
    assert len(config_scc) <= 9, (
        f"core.config SCC regressed above 9 ({len(config_scc)}): {sorted(config_scc)}"
    )

    freed_core_modules = (
        "core._context_state",
        "core._managed_binary_paths",
        "core._managed_jar_dir",
        "core._resource_budget",
        "core.dependencies",
        "core.docs_links",
        "core.managed_binary_catalog",
        "core.pixi_tools",
        "core.progress",
        "core.resource_policy",
        "core.result_context",
        "core.result_warnings",
        "core.utils",
    )
    in_config_scc = [
        mod for mod in freed_core_modules if (PKG_PREFIX + mod) in config_scc
    ]
    assert not in_config_scc, f"Modules re-entered core.config SCC: {in_config_scc}"

    in_any_scc = [
        mod
        for mod in freed_core_modules
        if any((PKG_PREFIX + mod) in comp for comp in sccs)
    ]
    assert not in_any_scc, f"Freed Phase 10 modules entered an SCC > 1: {in_any_scc}"


def test_2606_p10_guard_included_in_queue_targets_for_core_changes() -> None:
    for path in (
        "src/wgsextract_cli/core/managed_binary_catalog.py",
        "src/wgsextract_cli/core/resource_policy.py",
        "src/wgsextract_cli/core/utils.py",
    ):
        targets = queue_test_targets([path], repository=ROOT)
        assert "tests/test_phase10_core_scc_guard.py" in targets
        assert len(targets) <= 30, f"Unexpectedly wide queue_test_targets for {path}"


def test_2606_p10_fanout_reductions_and_leaf_selector_soundness() -> None:
    # Phase 10 baseline (all 11 core/ modules trapped in 18-module SCC): 588 tests.
    catalog_selected = select_tests(
        ["src/wgsextract_cli/core/managed_binary_catalog.py"], repository=ROOT
    )
    assert isinstance(catalog_selected, list)
    assert len(catalog_selected) < 350, (
        f"managed_binary_catalog fan-out regressed: {len(catalog_selected)}"
    )
    assert "tests/test_deps_host.py" in catalog_selected
    assert "tests/test_tool_resolution.py" in catalog_selected

    resource_selected = select_tests(
        ["src/wgsextract_cli/core/resource_policy.py"], repository=ROOT
    )
    assert isinstance(resource_selected, list)
    # 440 since the most widely imported core modules stopped importing
    # resource_policy; before that, new test files had brought it to 540.
    assert len(resource_selected) < 540, (
        f"resource_policy fan-out regressed: {len(resource_selected)}"
    )
    assert "tests/test_alignment_memory.py" in resource_selected
    assert "tests/test_tool_resolution.py" in resource_selected

    # Leaf edits still select all dependent callers' tests and ARM64 routing.
    assert arm64_platform_relevant(["src/wgsextract_cli/core/_managed_binary_paths.py"])

    paths_selected = select_tests(
        ["src/wgsextract_cli/core/_managed_binary_paths.py"], repository=ROOT
    )
    assert isinstance(paths_selected, list)
    for expected in (
        "tests/test_deps_host.py",
        "tests/test_tool_resolution.py",
        "tests/test_phase10_core_scc_decoupling.py",
    ):
        assert expected in paths_selected, f"Missing expected target: {expected}"

    jar_dir_selected = select_tests(
        ["src/wgsextract_cli/core/_managed_jar_dir.py"], repository=ROOT
    )
    assert isinstance(jar_dir_selected, list)
    for expected in (
        "tests/test_machine_install.py",
        "tests/test_tool_resolution.py",
        "tests/test_phase10_core_scc_decoupling.py",
    ):
        assert expected in jar_dir_selected, f"Missing expected target: {expected}"

    budget_selected = select_tests(
        ["src/wgsextract_cli/core/_resource_budget.py"], repository=ROOT
    )
    assert isinstance(budget_selected, list)
    for expected in (
        "tests/test_alignment_memory.py",
        "tests/test_logic.py",
        "tests/test_phase8_core_scc_decoupling.py",
        "tests/test_phase10_core_scc_decoupling.py",
    ):
        assert expected in budget_selected, f"Missing expected target: {expected}"
