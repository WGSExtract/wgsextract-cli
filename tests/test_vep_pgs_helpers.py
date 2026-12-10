"""Regressions for shared test helpers in ``tests.vep_pgs_helpers``."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from tests.fake_tool_launchers import expose_tool_fakes, python_tool
from tests.vep_pgs_helpers import (
    FakeVepTarget,
    InProcessVepDispatcher,
    run_cli_in_process,
)
from wgsextract_cli.core.config import (
    get_config_path,
    reload_settings,
    set_config_path,
    settings,
)
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.process_registry import managed_process, run_captured_pipes


def test_in_process_vep_dispatcher_leaves_version_probes_on_real_subprocess_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #2599 review: ``vep --version`` must run as a real subprocess so
    Windows' ``_read_windows_probe_pipes`` gets genuine ``TextIOWrapper`` pipes,
    while ``-i`` annotation invocations still run in-process."""
    bindir = tmp_path / "fakebin"
    log = tmp_path / "vep_calls.jsonl"
    launcher = python_tool(
        bindir,
        "vep",
        (
            "import sys\n"
            'if "-i" not in sys.argv[1:]:\n'
            '    print("fake-vep-probe 1.0")\n'
            "    sys.exit(0)\n"
            "sys.exit(99)\n"
        ),
    )

    dispatcher = InProcessVepDispatcher(monkeypatch)
    dispatcher.register(launcher, FakeVepTarget(log, exit_code=0, sleep=0))
    expose_tool_fakes(monkeypatch, bindir, "vep")
    clear_tool_caches()

    with managed_process(
        [str(launcher), "--version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        # Windows' _read_windows_probe_pipes asserts both pipes are TextIOWrapper.
        assert isinstance(proc.stdout, io.TextIOWrapper)
        assert isinstance(proc.stderr, io.TextIOWrapper)
        assert proc.pid > 0
        stdout, _ = proc.communicate(timeout=10)
        assert proc.returncode == 0
        assert "fake-vep-probe 1.0" in stdout

    probe = run_captured_pipes(
        [str(launcher), "--version"], timeout=10, checkpoint=lambda: None
    )
    assert probe.returncode == 0
    assert "fake-vep-probe 1.0" in probe.stdout
    verify_dependencies(["vep"])
    assert not log.exists()

    inp = tmp_path / "input.vcf"
    inp.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    out = tmp_path / "out.txt"
    with managed_process(
        [str(launcher), "-i", str(inp), "-o", str(out)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.pid == 0
        assert proc.wait() == 0

    assert out.is_file()
    assert Path(f"{out}_summary.html").is_file()
    logged = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(logged) == 1
    assert "-i" in logged[0]
    assert str(inp) in logged[0]


def test_run_cli_in_process_isolates_child_config_and_preserves_caller_state(
    tmp_path: Path,
) -> None:
    """PR #2599 review: ``run_cli_in_process`` must preserve the caller's config
    path and in-memory settings without reloading, isolate the child's
    ``--config`` like a subprocess, and not raise on an invalid CLI config."""
    caller_cfg = tmp_path / "caller.toml"
    caller_cfg.write_text("cpu_threads = 2\n", encoding="utf-8")
    child_cfg = tmp_path / "child.toml"
    child_cfg.write_text("cpu_threads = 4\n", encoding="utf-8")
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("cpu_threads = [unclosed\n", encoding="utf-8")

    in_memory_out = str(tmp_path / "caller-only-outdir")
    set_config_path(caller_cfg)
    reload_settings()
    settings["output_directory"] = in_memory_out
    expected_path = caller_cfg.resolve()
    expected_settings = dict(settings)

    try:
        # 1. Child with --config must not overwrite caller's path or settings.
        code, stdout, stderr = run_cli_in_process(
            ["--config", str(child_cfg), "--version"]
        )
        assert code == 0, stderr
        assert stdout
        assert get_config_path() == expected_path
        assert dict(settings) == expected_settings

        # 2. Invalid --config must return exit code 1, not raise in cleanup.
        code, _, stderr = run_cli_in_process(["--config", str(bad_cfg), "--version"])
        assert code == 1
        assert "Configuration error:" in stderr
        assert bad_cfg.name in stderr
        assert get_config_path() == expected_path
        assert dict(settings) == expected_settings

        # 3. Child without --config uses the default config, not the caller's
        # path, and cleanup never reloads the caller's file from disk.
        caller_cfg.write_text("cpu_threads = [corrupted-after-load\n", encoding="utf-8")
        code, stdout, stderr = run_cli_in_process(["--version"])
        assert code == 0, stderr
        assert stdout
        assert get_config_path() == expected_path
        assert dict(settings) == expected_settings
    finally:
        set_config_path(None)
        reload_settings()
