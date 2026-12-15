"""Phase 8 (#2606): runtime monkeypatch-preservation and cancellation regressions."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PKG_PREFIX = "wgsextract_cli" + "."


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


def test_2606_p8_run_log_state_honors_live_and_wrapping_run_log_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    active_spy = MagicMock(wraps=run_log.active_run_log)
    record_spy = MagicMock(wraps=run_log.record_command)
    monkeypatch.setattr(run_log, "active_run_log", active_spy)
    monkeypatch.setattr(run_log, "record_command", record_spy)

    with run_log.run_logging(args, ["info"]):
        assert _run_log_state.active_run_log() is True
        assert active_spy.call_count == 1
        assert _run_log_state.active_log_path() == log_path
        _run_log_state.record_command(["bgzip", "--version"])
        assert record_spy.call_count == 1
    assert _run_log_state.active_run_log() is False
    assert active_spy.call_count == 2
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


def test_2606_p8_context_executor_cancels_child_spawned_during_cold_import_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 regression: worker imports process_registry, spawns a child, and exits
    during worker.join(); the final post-join cancel pass must terminate it."""
    from wgsextract_cli.core import _context_executor, execution_context

    reg_key = PKG_PREFIX + "core.process_registry"
    saved_module = sys.modules.get(reg_key)
    scope = object()
    worker_started = threading.Event()
    allow_spawn = threading.Event()
    worker_spawned = threading.Event()
    spawned: list[subprocess.Popen[bytes]] = []

    def task() -> None:
        worker_started.set()
        assert allow_spawn.wait(timeout=5)
        import wgsextract_cli.core.process_registry as reg_mod

        assert reg_key in sys.modules
        proc = reg_mod.proc_registry.spawn(
            "p8-cold-import",
            [sys.executable, "-c", "import time; time.sleep(60)"],
        )
        spawned.append(proc)
        worker_spawned.set()

    pool = _context_executor.ContextThreadPoolExecutor(max_workers=1)
    try:
        with execution_context.bound(process_scope=scope):
            pool.submit(task)
        assert worker_started.wait(timeout=5)

        # Hide process_registry before _cancel_and_join polls so both the entry
        # poll and loop-top poll see it absent, then release the worker inside
        # worker.join() so it imports process_registry, spawns, and exits
        # before worker.join() returns.
        monkeypatch.delitem(sys.modules, reg_key, raising=False)
        worker = next(iter(pool._threads))
        real_join = worker.join
        released = False

        def synchronized_join(timeout: float | None = None) -> None:
            nonlocal released
            if not released:
                released = True
                allow_spawn.set()
                assert worker_spawned.wait(timeout=5)
                real_join(timeout=5)
                return
            real_join(timeout=timeout)

        monkeypatch.setattr(worker, "join", synchronized_join)
        pool._cancel_and_join(scope)

        assert len(spawned) == 1
        assert spawned[0].poll() is not None, (
            "Child spawned during final worker.join() was left running"
        )
    finally:
        for proc in spawned:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        if saved_module is not None:
            sys.modules[reg_key] = saved_module
        pool.shutdown(wait=True, cancel_futures=True)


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
