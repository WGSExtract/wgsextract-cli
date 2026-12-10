"""Focused tests for in-process CLI dispatch and atomic aligner-index caches."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_cli import (
    _matches_executable,
    install_spawn_hooks,
)
from tests.htslib_helpers import needs_tools
from wgsextract_cli.core import config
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


@needs_tools("bwa")
def test_cached_bwa_index_produces_real_index_and_ignores_fake_bwa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    assert shutil.which("minimap2") is not None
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
