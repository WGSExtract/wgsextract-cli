"""Focused tests for in-process CLI dispatch and atomic aligner-index caches."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_cli import (
    _matches_executable,
    install_spawn_hooks,
    run_cli_in_process,
)
from tests.htslib_helpers import needs_tools
from tests.prepared_data import cacheable_tool
from wgsextract_cli import api
from wgsextract_cli import main as cli_main
from wgsextract_cli.core import config, execution_context, stop
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.utils import run_command


def test_exact_path_matching_never_dispatches_by_basename(tmp_path: Path) -> None:
    fake_py = python_tool(tmp_path / "bin", "python", "print('fake-python')\n")
    assert not _matches_executable(str(fake_py), sys.executable)
    assert not _matches_executable(
        "python", sys.executable, {"PATH": str(tmp_path / "bin")}
    )
    assert _matches_executable(sys.executable, sys.executable)


def test_fake_python_subprocess_is_not_intercepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ran.txt"
    fake_py = python_tool(
        tmp_path / "bin",
        "python",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('real-subproc', encoding='utf-8')\n",
    )
    install_spawn_hooks(monkeypatch, in_process_cli=True, noop=True)
    proc = proc_registry.spawn(
        "test-fake-py",
        [str(fake_py), "-m", "wgsextract_cli.main", "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.wait() == 0
    finally:
        proc_registry.unregister_process("test-fake-py", proc)
    assert marker.read_text(encoding="utf-8") == "real-subproc"


def test_in_process_cli_isolates_config_and_captures_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "custom.toml"
    custom.write_text("cpu_threads = 7\n", encoding="utf-8")
    before_args = config.config_args()
    before_threads = config.settings.get("cpu_threads")

    install_spawn_hooks(monkeypatch, in_process_cli=True)
    stdout_log = tmp_path / "out.log"
    stderr_log = tmp_path / "err.log"
    with (
        stdout_log.open("w", encoding="utf-8") as out_f,
        stderr_log.open("w", encoding="utf-8") as err_f,
    ):
        proc = proc_registry.spawn(
            "test-version",
            [
                sys.executable,
                "-m",
                "wgsextract_cli.main",
                "--config",
                str(custom),
                "--version",
            ],
            stdout=out_f,
            stderr=err_f,
            text=True,
        )
        try:
            assert proc.wait() == 0
        finally:
            proc_registry.unregister_process("test-version", proc)

    assert "wgsextract" in stdout_log.read_text(encoding="utf-8").lower()
    assert config.config_args() == before_args
    assert config.settings.get("cpu_threads") == before_threads


def test_in_process_cli_inside_scoped_config_preserves_global_config_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scoped_cfg = tmp_path / "scoped.toml"
    scoped_cfg.write_text("cpu_threads = 5\n", encoding="utf-8")
    child_cfg = tmp_path / "child.toml"
    child_cfg.write_text("cpu_threads = 9\n", encoding="utf-8")

    before_proc_path = config.get_config_path()
    before_proc_args = config.config_args()
    before_proc_threads = config.settings.get("cpu_threads")
    before_stdout, before_stderr = sys.stdout, sys.stderr
    root_logger = logging.getLogger()
    sentinel_handler = logging.NullHandler()
    orig_level = root_logger.level
    root_logger.addHandler(sentinel_handler)
    root_logger.setLevel(logging.WARNING)
    before_handlers = list(root_logger.handlers)

    install_spawn_hooks(monkeypatch, in_process_cli=True)
    try:
        with api.scoped_config(scoped_cfg):
            proc = proc_registry.spawn(
                "test-scoped-child",
                [
                    sys.executable,
                    "-m",
                    "wgsextract_cli.main",
                    "--config",
                    str(child_cfg),
                    "--debug",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.wait() == 0
                out, _err = proc.communicate()
            finally:
                proc_registry.unregister_process("test-scoped-child", proc)

            assert "usage:" in out.lower()
            assert config.get_config_path() == scoped_cfg.resolve()
            assert config.settings.get("cpu_threads") == 5
            assert sys.stdout is before_stdout
            assert sys.stderr is before_stderr
            assert root_logger.handlers == before_handlers
            assert root_logger.level == logging.WARNING
    finally:
        root_logger.removeHandler(sentinel_handler)
        root_logger.setLevel(orig_level)

    assert config.get_config_path() == before_proc_path
    assert config.config_args() == before_proc_args
    assert config.settings.get("cpu_threads") == before_proc_threads


def test_nested_in_process_cli_restores_parent_stop_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_spawn_hooks(monkeypatch, in_process_cli=True)
    orig_sigint = signal.getsignal(signal.SIGINT)
    orig_sigterm = signal.getsignal(signal.SIGTERM)

    with stop.signal_handlers():
        outer_sigint = signal.getsignal(signal.SIGINT)
        outer_sigterm = signal.getsignal(signal.SIGTERM)
        assert outer_sigint is not orig_sigint
        assert outer_sigterm is not orig_sigterm
        assert stop._installed is True
        assert stop._delivered is False
        assert stop.signum is None
        assert stop.checkpoints_enabled() is True

        # A child CLI enters and exits stop.signal_handlers() (calling stop.reset()).
        proc = proc_registry.spawn(
            "test-nested-stop-active",
            [sys.executable, "-m", "wgsextract_cli.main", "--debug"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.wait() == 0
            out, _err = proc.communicate()
        finally:
            proc_registry.unregister_process("test-nested-stop-active", proc)

        assert "usage:" in out.lower()
        assert stop._installed is True
        assert stop._delivered is False
        assert stop.signum is None
        assert stop.checkpoints_enabled() is True
        assert signal.getsignal(signal.SIGINT) is outer_sigint
        assert signal.getsignal(signal.SIGTERM) is outer_sigterm

        # A child CLI also sees a clean stop state and restores non-default
        # signum and _delivered flags on the parent.
        stop.signum = int(signal.SIGINT)
        stop._delivered = True
        proc2 = proc_registry.spawn(
            "test-nested-stop-delivered",
            [sys.executable, "-m", "wgsextract_cli.main", "--debug"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc2.wait() == 0
            out2, _err2 = proc2.communicate()
        finally:
            proc_registry.unregister_process("test-nested-stop-delivered", proc2)

        assert "usage:" in out2.lower()
        assert stop._installed is True
        assert stop._delivered is True
        assert stop.signum == int(signal.SIGINT)
        assert signal.getsignal(signal.SIGINT) is outer_sigint
        assert signal.getsignal(signal.SIGTERM) is outer_sigterm

    assert stop._installed is False
    assert stop._delivered is False
    assert stop.signum is None
    assert signal.getsignal(signal.SIGINT) is orig_sigint
    assert signal.getsignal(signal.SIGTERM) is orig_sigterm


@needs_tools("bwa")
def test_cached_bwa_index_produces_real_index_and_ignores_fake_bwa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bwa = shutil.which("bwa")
    if bwa is None or not cacheable_tool(bwa):
        pytest.skip("bwa is not a direct executable on PATH")
    ref1 = tmp_path / "a" / "ref.fa"
    ref2 = tmp_path / "b" / "ref.fa"
    ref1.parent.mkdir()
    ref2.parent.mkdir()
    seq = ">chr1\n" + ("ACGT" * 200) + "\n"
    ref1.write_text(seq, encoding="utf-8")
    ref2.write_text(seq, encoding="utf-8")

    install_spawn_hooks(monkeypatch, cache_bwa_index=True)
    run_command(["bwa", "index", str(ref1)], capture_output=True)
    run_command(["bwa", "index", str(ref2)], capture_output=True)
    for suffix in bwa_index.INDEX_SUFFIXES:
        assert (
            Path(f"{ref1}{suffix}").read_bytes() == Path(f"{ref2}{suffix}").read_bytes()
        )

    # A fake bwa with the same basename on PATH must not match the real bwa cache.
    marker = tmp_path / "fake-bwa-ran"
    fake_bwa = python_tool(
        tmp_path / "fakebin",
        "bwa",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ok', encoding='utf-8')\n",
    )
    run_command([str(fake_bwa), "index", str(ref1)], capture_output=True)
    assert marker.read_text(encoding="utf-8") == "ok"


@needs_tools("minimap2")
def test_cached_minimap2_index_produces_identical_mmi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    minimap2 = shutil.which("minimap2")
    if minimap2 is None or not cacheable_tool(minimap2):
        pytest.skip("minimap2 is not a direct executable on PATH")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + ("ACGTACGT" * 200) + "\n", encoding="utf-8")
    mmi1, mmi2 = tmp_path / "a.mmi", tmp_path / "b.mmi"

    install_spawn_hooks(monkeypatch, cache_minimap2_index=True)
    run_command(
        ["minimap2", "-x", "map-ont", "-t", "2", "-d", str(mmi1), str(ref)],
        capture_output=True,
    )
    run_command(
        ["minimap2", "-x", "map-ont", "-t", "1", "-d", str(mmi2), str(ref)],
        capture_output=True,
    )
    assert mmi1.read_bytes() == mmi2.read_bytes()
    assert mmi1.stat().st_size > 0


def test_run_cli_in_process_resets_full_execution_context_including_cli_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[execution_context.ExecutionContext] = []

    def fake_main(argv: Sequence[str] | None = None) -> None:
        del argv
        observed.append(execution_context.current())

    monkeypatch.setattr(cli_main, "main", fake_main)

    with execution_context.bound(
        cli_run=True,
        server_job=True,
        json_mode=True,
        allow_large_download=True,
        network_mode="off",
    ):
        rc, _, _ = run_cli_in_process(["--version"])
        assert rc == 0
        assert execution_context.current().cli_run is True
        assert execution_context.current().server_job is True
        assert execution_context.current().json_mode is True
        assert execution_context.current().network_mode == "off"

    assert len(observed) == 1
    child_ctx = observed[0]
    fresh = execution_context.ExecutionContext(config=child_ctx.config)
    assert child_ctx == fresh
    assert child_ctx.cli_run is False
    assert child_ctx.config is not None


def test_run_cli_in_process_isolates_argv_cwd_env_stdin_and_system_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], Path, str | None, str]] = []

    def fake_main(argv: Sequence[str] | None = None) -> None:
        seen.append(
            (
                list(sys.argv),
                Path.cwd().resolve(),
                os.environ.get("WGSE_IN_PROCESS_TEST"),
                sys.stdin.read(),
            )
        )
        sys.argv.append("--mutated")
        os.chdir(tmp_path)
        os.environ["WGSE_IN_PROCESS_LEAK"] = "leaked"
        if argv == ["exit-none"]:
            raise SystemExit(None)
        if argv == ["exit-code"]:
            raise SystemExit(3)
        if argv == ["exit-str"]:
            raise SystemExit("fatal message")

    monkeypatch.setattr(cli_main, "main", fake_main)
    before_argv = list(sys.argv)
    before_cwd = Path.cwd().resolve()
    child_dir = tmp_path / "child"
    child_dir.mkdir()

    rc_none, _, err_none = run_cli_in_process(
        ["--parent-pid", "12345", "exit-none"],
        cwd=child_dir,
        env={**os.environ, "WGSE_IN_PROCESS_TEST": "child-val"},
        stdin_str="hello-stdin",
    )
    assert rc_none == 0
    assert err_none == ""
    assert seen[0][0][1:] == ["exit-none"]
    assert seen[0][1] == child_dir.resolve()
    assert seen[0][2] == "child-val"
    assert seen[0][3] == "hello-stdin"
    assert sys.argv == before_argv
    assert Path.cwd().resolve() == before_cwd
    assert "WGSE_IN_PROCESS_TEST" not in os.environ
    assert "WGSE_IN_PROCESS_LEAK" not in os.environ

    rc_code, _, _ = run_cli_in_process(["exit-code"], stdin_str="")
    assert rc_code == 3

    rc_str, _, err_str = run_cli_in_process(["exit-str"], stdin_str="")
    assert rc_str == 1
    assert "fatal message\n" in err_str
    assert sys.argv == before_argv
    assert Path.cwd().resolve() == before_cwd


def test_dispatch_setup_failure_removes_log_collector(monkeypatch):
    import io
    from argparse import Namespace

    from wgsextract_cli.cli.dispatch import dispatch_command

    class BrokenFlush(io.StringIO):
        def flush(self):
            raise OSError("stdout flush failed")

    handlers = list(logging.getLogger().handlers)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", BrokenFlush())
        with pytest.raises(OSError, match="stdout flush failed"):
            dispatch_command(Namespace(func=lambda args: None, json=True), set())
    assert logging.getLogger().handlers == handlers


def test_main_joins_parent_monitor_after_command():
    import threading

    before = set(threading.enumerate())
    cli_main.main(["--parent-pid", str(os.getpid()), "config"])
    monitors = [
        thread
        for thread in threading.enumerate()
        if thread not in before and "monitor_parent" in thread.name
    ]
    assert not monitors, "parent monitor outlived main"
