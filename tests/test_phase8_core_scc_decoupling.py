"""Phase 8 (#2606): guard core SCC #0 decoupling and live monkeypatch seams."""

from __future__ import annotations

import ast
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.ci_select_tests import import_graph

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
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/core/_bgzf_magic.py", ("wgsextract_cli",)
    )
    _assert_no_prefix(ROOT / "src/wgsextract_cli/core/errors.py", ("wgsextract_cli",))
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/core/alignment/_host_memory.py",
        ("wgsextract_cli",),
    )
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/core/alignment/_index_sidecars.py",
        (
            PKG_PREFIX + "core.alignment.publication",
            PKG_PREFIX + "core.alignment.samtools_commands",
            PKG_PREFIX + "core.atomic_output",
            PKG_PREFIX + "core.utils",
            PKG_PREFIX + "core.config",
        ),
    )
    _assert_no_prefix(
        ROOT / "src/wgsextract_cli/core/_run_log_state.py",
        (
            PKG_PREFIX + "core.run_log",
            PKG_PREFIX + "core.result_context",
            PKG_PREFIX + "core.dependency_checks",
            PKG_PREFIX + "core.tool_versions",
            PKG_PREFIX + "core.utils",
            PKG_PREFIX + "core.config",
            PKG_PREFIX + "policy",
        ),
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
    assert not (graph.unsafe - {"scripts.ci_check_moves"}), sorted(graph.unsafe)


def test_2606_p8_core_scc0_ceiling_and_exited_modules() -> None:
    graph = import_graph(ROOT)
    sccs = _tarjan_sccs(graph.edges)
    config_mod = PKG_PREFIX + "core.config"
    config_scc = set(next((comp for comp in sccs if config_mod in comp), ()))

    # Reduced from 64 -> 36 on origin/main (and 58 -> 31 after Batch #18 breaks
    # core.config -> core.working_copies).
    assert len(config_scc) <= 36, (
        f"core.config SCC regressed to {len(config_scc)} modules: "
        f"{sorted(m.removeprefix(PKG_PREFIX) for m in config_scc)}"
    )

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


def test_2606_p8_host_memory_honors_alignment_memory_monkeypatches(
    monkeypatch: pytest.MonkeyPatch, ram: Callable[..., None]
) -> None:
    from wgsextract_cli.core import resource_policy
    from wgsextract_cli.core.alignment import _host_memory, samtools_commands
    from wgsextract_cli.core.alignment import memory as alignment_memory

    gib = 1024**3
    ram(32 * gib, available=12 * gib)
    assert _host_memory.total_memory() == 32 * gib
    assert _host_memory.available_memory() == 12 * gib

    monkeypatch.setattr(alignment_memory, "total_memory", lambda: 8 * gib)
    assert _host_memory.current_total_memory() == 8 * gib
    # 50% of 8 GiB across 4 threads = 1024M, so 4G is lowered to 1024M.
    assert samtools_commands.sort_memory("4", "4G", log=False) == "1024M"
    # 25% of 8 GiB across 2 threads = 1G.
    assert resource_policy.get_resource_defaults("2", None) == ("2", "1G")

    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * gib)
    assert _host_memory.total_memory() == 64 * gib


def test_2606_p8_atomic_output_honors_live_publication_and_temp_directory_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import atomic_output, temp_directory
    from wgsextract_cli.core.alignment import publication

    seen_retired: list[Path] = []
    monkeypatch.setattr(
        publication,
        "retired_alignment_indexes",
        lambda final, **kwargs: (seen_retired.append(final), ())[1],
    )
    bam = tmp_path / "sample.bam"
    with atomic_output.atomic_output(bam) as staged:
        Path(staged).write_bytes(b"bam")
    assert seen_retired == [bam]

    linked: list[tuple[Path, Path, bool]] = []
    real_link_new_file = atomic_output.link_new_file

    def fake_link_new_file(
        source: Path, destination: Path, *, locked: bool = True
    ) -> object:
        linked.append((Path(source), Path(destination), locked))
        return real_link_new_file(source, destination, locked=locked)

    monkeypatch.setattr(temp_directory, "link_new_file", fake_link_new_file)
    staged_file = tmp_path / "staged.txt"
    final_file = tmp_path / "final.txt"
    staged_file.write_text("ok", encoding="utf-8")
    atomic_output.publish_new_output_set({staged_file: final_file})
    assert linked == [(staged_file, final_file, False)]


def test_2606_p8_clear_tool_caches_honors_live_mimalloc_and_remote_input_patches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core import dependencies, mimalloc, remote_input

    calls: list[str] = []
    monkeypatch.setattr(
        mimalloc, "clear_allocator_caches", lambda: calls.append("mimalloc")
    )
    monkeypatch.setattr(
        remote_input, "clear_remote_input_cache", lambda: calls.append("remote_input")
    )
    dependencies.clear_tool_caches()
    assert calls == ["mimalloc", "remote_input"]

    # When absent from sys.modules, clear_tool_caches must not import them.
    mimalloc_key = PKG_PREFIX + "core.mimalloc"
    remote_key = PKG_PREFIX + "core.remote_input"
    monkeypatch.delitem(sys.modules, mimalloc_key, raising=False)
    monkeypatch.delitem(sys.modules, remote_key, raising=False)
    dependencies.clear_tool_caches()
    assert mimalloc_key not in sys.modules
    assert remote_key not in sys.modules


def test_2606_p8_run_log_state_honors_live_run_log_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    import json

    from wgsextract_cli.core import _run_log_state, dependency_checks, run_log

    recorded: list[list[str]] = []
    monkeypatch.setattr(run_log, "active_run_log", lambda: True)
    monkeypatch.setattr(
        run_log, "record_command", lambda cmd: recorded.append(list(cmd))
    )
    assert _run_log_state.active_run_log() is True
    _run_log_state.record_command(["samtools", "--version"])
    assert recorded == [["samtools", "--version"]]

    monkeypatch.undo()
    monkeypatch.setattr(dependency_checks, "get_tool_version", lambda tool: None)
    log_path = tmp_path / "run.log"
    args = argparse.Namespace(log_file=str(log_path), log_dir=None, _command="info")
    with run_log.run_logging(args, ["info"]):
        assert _run_log_state.active_run_log() is True
        assert _run_log_state.active_log_path() == log_path
        _run_log_state.record_command(["bgzip", "--version"])
    assert _run_log_state.active_run_log() is False
    provenance = json.loads(
        Path(f"{log_path}.provenance.json").read_text(encoding="utf-8")
    )
    assert provenance["commands"] == [["bgzip", "--version"]]


def test_2606_p8_stop_propagate_honors_live_operation_signals_checkpoint_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core import execution_context, operation_signals, stop

    hits: list[str] = []
    monkeypatch.setattr(operation_signals, "checkpoint", lambda: hits.append("patched"))
    stop.propagate_child_stop(0)
    assert hits == ["patched"]

    # Fallback path when operation_signals is not in sys.modules still enforces cancel token.
    token = operation_signals.CancelToken()
    token.cancel()
    op_key = PKG_PREFIX + "core.operation_signals"
    monkeypatch.delitem(sys.modules, op_key, raising=False)
    with execution_context.bound(cancel=token):
        with pytest.raises(operation_signals.Cancelled):
            stop.propagate_child_stop(0)
    assert op_key not in sys.modules


def test_2606_p8_context_executor_cancel_honors_live_process_registry_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core import _context_executor, process_registry

    events: list[tuple[str, object]] = []

    class SpyRegistry:
        def cancel(self, scope: object | None = None) -> None:
            events.append(("cancel", scope))

        def accept_new(self, scope: object | None = None) -> None:
            events.append(("accept_new", scope))

    monkeypatch.setattr(process_registry, "proc_registry", SpyRegistry())
    scope = object()
    pool = _context_executor.ContextThreadPoolExecutor(max_workers=1)
    pool._cancel_and_join(scope)
    assert events == [("cancel", scope), ("accept_new", scope)]


def test_2606_p8_reexported_identities_preserved() -> None:
    from wgsextract_cli.core import (
        _bgzf_magic,
        atomic_output,
        bgzf,
        errors,
        network_policy,
        temp_directory,
        utils,
    )
    from wgsextract_cli.core.alignment import (
        _host_memory,
        _index_sidecars,
        memory,
        publication,
        samtools_commands,
    )

    assert utils.WGSExtractError is errors.WGSExtractError
    assert utils.UsageError is errors.UsageError
    assert utils.MissingDependencyError is errors.MissingDependencyError
    assert network_policy.NetworkRestricted is errors.NetworkRestricted
    assert network_policy.DownloadRequired is errors.DownloadRequired
    assert bgzf.is_bgzf_stream is _bgzf_magic.is_bgzf_stream
    assert temp_directory.link_new_file is atomic_output.link_new_file
    assert (
        publication.retired_alignment_indexes
        is _index_sidecars.retired_alignment_indexes
    )
    assert memory.total_memory is _host_memory.total_memory
    assert samtools_commands.parse_memory is _host_memory.parse_memory
