import sys
import time
from contextlib import suppress
from unittest.mock import Mock

import psutil
import pytest

from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import needs_htslib, sam_to_bam
from wgsextract_cli.core import keep_awake as awake


def test_disabled_does_not_probe_or_launch(monkeypatch):
    which = Mock(side_effect=AssertionError("must not probe"))
    monkeypatch.setattr(awake.shutil, "which", which)
    with awake.keep_awake(False):
        pass
    which.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inhibitor executable")
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_1746_inhibitor_tree_is_reaped_without_masking_failure(
    tmp_path, monkeypatch, platform
):
    pids = tmp_path / "pids"
    child = (
        "import os, signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"p = Path({str(pids)!r}); "
        "p.with_suffix('.new').write_text(sys.argv[1] + ' ' + str(os.getpid())); "
        "p.with_suffix('.new').replace(p); time.sleep(60)"
    )
    name = "systemd-inhibit" if platform == "linux" else "caffeinate"
    helper = python_tool(
        tmp_path,
        name,
        "import os, subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}, str(os.getpid())])\n",
    )
    monkeypatch.setattr(awake.sys, "platform", platform)
    monkeypatch.setattr(
        awake.shutil, "which", lambda tool: str(helper) if tool == name else None
    )
    with pytest.raises(RuntimeError, match="command failed"), awake.keep_awake(True):
        deadline = time.monotonic() + 10
        while not pids.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        helper_pid, child_pid = map(int, pids.read_text(encoding="utf-8").split())
        raise RuntimeError("command failed")
    assert not psutil.pid_exists(helper_pid)
    with suppress(psutil.NoSuchProcess):
        process = psutil.Process(child_pid)
        try:
            terminated = {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
            deadline = time.monotonic() + 2
            while process.status() not in terminated and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.status() in terminated
        finally:
            with suppress(psutil.NoSuchProcess):
                process.kill()


@pytest.mark.parametrize("previous", [0, 0x80000002])
def test_windows_restores_previous_state_even_on_failure(monkeypatch, previous):
    monkeypatch.setattr(awake.sys, "platform", "win32")
    state = Mock(return_value=previous)
    monkeypatch.setattr(awake, "_windows_execution_state", lambda: state)
    with pytest.raises(ValueError), awake.keep_awake(True):
        raise ValueError("caller error")
    assert [call.args[0] for call in state.call_args_list] == (
        [0x80000001, previous] if previous else [0x80000001]
    )


def test_2656_windows_execution_state_binds_explicit_32bit_uint(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    set_state = Mock(return_value=0x80000000)
    kernel32 = SimpleNamespace(SetThreadExecutionState=set_state)
    loaded: list[tuple[str, bool]] = []

    def fake_windll(name: str, *, use_last_error: bool = False) -> SimpleNamespace:
        loaded.append((name, use_last_error))
        return kernel32

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
    bound = awake._windows_execution_state()
    assert loaded == [("kernel32", True)]
    assert bound is set_state
    assert set_state.argtypes == (ctypes.c_uint32,)
    assert set_state.restype is ctypes.c_uint32


def test_config_and_run_specific_disable_override(monkeypatch):
    from wgsextract_cli.cli.parser import build_parser, parse_args
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "keep_awake", True)
    args, _ = parse_args(*build_parser(), ["reads", "extract", "--region", "y"])
    assert args.keep_awake is True
    args, _ = parse_args(
        *build_parser(), ["--no-keep-awake", "reads", "extract", "--region", "y"]
    )
    assert args.keep_awake is False
    args, _ = parse_args(
        *build_parser(), ["reads", "extract", "--region", "y", "--no-keep-awake"]
    )
    assert args.keep_awake is False


@needs_htslib
def test_tiny_extract_succeeds_with_unavailable_inhibitor(tmp_path, monkeypatch):
    from wgsextract_cli.main import main

    bam = sam_to_bam(
        ["@SQ\tSN:chrY\tLN:10", "read\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"],
        tmp_path / "tiny.bam",
    )
    original_which = awake.shutil.which
    monkeypatch.setattr(
        awake.shutil,
        "which",
        lambda name: (
            None if name in ("caffeinate", "systemd-inhibit") else original_which(name)
        ),
    )
    # Only the inhibitor launch is unavailable; actual samtools still executes.
    main(
        [
            "reads",
            "extract",
            "--region",
            "y",
            "--input",
            bam,
            "--outdir",
            str(tmp_path / "o"),
            "--keep-awake",
            "--threads",
            "2",
        ]
    )
    assert (tmp_path / "o" / "tiny_Y.bam").is_file()
