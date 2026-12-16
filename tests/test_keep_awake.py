import os
import shlex
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import keep_awake as awake
from wgsextract_cli.core import process_registry


def _write_tiny_y_bam(bam_path: Path) -> str:
    try:
        import pysam
    except ImportError:
        return sam_to_bam(
            ["@SQ\tSN:chrY\tLN:10", "read\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"],
            bam_path,
        )
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chrY", "LN": 10}],
    }
    with pysam.AlignmentFile(str(bam_path), "wb", header=header) as writer:
        seg = pysam.AlignedSegment(writer.header)
        seg.query_name = "read"
        seg.flag = 0
        seg.reference_id = 0
        seg.reference_start = 0
        seg.mapping_quality = 60
        seg.cigar = ((0, 1),)
        seg.query_sequence = "A"
        seg.query_qualities = pysam.qualitystring_to_array("I")
        writer.write(seg)
    pysam.index(str(bam_path))
    return str(bam_path)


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
    name = "systemd-inhibit" if platform == "linux" else "caffeinate"
    if platform == "linux":
        arg_check = (
            '[ "$#" -eq 7 ] '
            '&& [ "$1" = "--what=idle:sleep" ] '
            '&& [ "$2" = "--who=wgsextract" ] '
            '&& [ "$3" = "--why=WGS Extract command is running" ] '
            '&& [ "$4" = "--mode=block" ] '
            f'&& [ "$5" = {shlex.quote(sys.executable)} ] '
            '&& [ "$6" = "-c" ] '
            '&& [ "$7" = "import sys; sys.stdin.buffer.read()" ] '
            "|| exit 2\n"
        )
    else:
        arg_check = (
            '[ "$#" -eq 3 ] '
            '&& [ "$1" = "-i" ] '
            '&& [ "$2" = "-w" ] '
            f'&& [ "$3" = "{os.getpid()}" ] '
            '&& [ "$3" -ge 2 ] 2>/dev/null '
            '&& [ "$3" -le 2147483647 ] 2>/dev/null '
            "|| exit 2\n"
        )
    helper = tmp_path / name
    # Double-fork via command substitution: the intermediate `sh -c` exits and
    # is reaped before `pids` is written, so `sleep 60` stays in `helper`'s
    # process group with `SIGTERM = SIG_IGN` while owned by init/subreaper for
    # immediate reaping on `SIGKILL`, and `helper` exits immediately after.
    helper.write_bytes(
        (
            "#!/bin/sh\n"
            "set -eu\n"
            f"{arg_check}"
            "trap '' TERM\n"
            f"pids={shlex.quote(str(pids))}\n"
            'child_pid=$(sh -c \'sleep 60 </dev/null >/dev/null 2>&1 & printf "%s\\n" "$!"\')\n'
            'printf "%s %s\\n" "$$" "$child_pid" > "${pids}.new"\n'
            'mv "${pids}.new" "$pids"\n'
        ).encode()
    )
    helper.chmod(0o755)

    real_time = process_registry.time
    real_safe_killpg = process_registry.safe_killpg
    helper_pid: int | None = None
    grace_polls = 0
    virtual_offset = 0.0
    events: list[tuple[str, int]] = []

    class _FastGraceTime:
        def monotonic(self) -> float:
            return real_time.monotonic() + virtual_offset

        def sleep(self, seconds: float) -> None:
            nonlocal grace_polls, virtual_offset
            # Run two short real polls so SIGTERM is delivered and confirmed
            # ignored before advancing past the 0.5 s grace window into SIGKILL.
            real_time.sleep(min(seconds, 0.005))
            grace_polls += 1
            if grace_polls == 2:
                virtual_offset = 0.5

    def _recording_safe_killpg(pgid: object, sig: int) -> bool:
        result = real_safe_killpg(pgid, sig)
        if result and helper_pid is not None and pgid == helper_pid:
            events.append(("poll", 0) if sig == 0 else ("signal", sig))
        return result

    monkeypatch.setattr(process_registry, "time", _FastGraceTime())
    monkeypatch.setattr(process_registry, "safe_killpg", _recording_safe_killpg)
    monkeypatch.setattr(awake.sys, "platform", platform)
    monkeypatch.setattr(
        awake.shutil, "which", lambda tool: str(helper) if tool == name else None
    )
    with pytest.raises(RuntimeError, match="command failed"), awake.keep_awake(True):
        deadline = time.monotonic() + 10
        while not pids.exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        helper_pid, descendant_pid = map(int, pids.read_text(encoding="utf-8").split())
        # Require the launcher to finish exiting so teardown exercises the
        # exited-leader process-group path deterministically.
        launcher_exited = False
        try:
            launcher = psutil.Process(helper_pid)
            exit_deadline = time.monotonic() + 2
            while time.monotonic() < exit_deadline:
                if launcher.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                    launcher_exited = True
                    break
                time.sleep(0.002)
        except psutil.NoSuchProcess:
            launcher_exited = True
        assert launcher_exited, f"inhibitor launcher {helper_pid} did not exit"
        raise RuntimeError("command failed")
    signals = [(idx, sig) for idx, (kind, sig) in enumerate(events) if kind == "signal"]
    assert [sig for _, sig in signals] == [signal.SIGTERM, signal.SIGKILL]
    term_idx, kill_idx = signals[0][0], signals[1][0]
    assert ("poll", 0) in events[term_idx + 1 : kill_idx]
    assert not psutil.pid_exists(helper_pid)
    terminated = {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    with suppress(psutil.NoSuchProcess):
        descendant = psutil.Process(descendant_pid)
        try:
            deadline = time.monotonic() + 2
            while descendant.status() not in terminated and time.monotonic() < deadline:
                time.sleep(0.002)
            assert descendant.status() in terminated
        finally:
            with suppress(psutil.NoSuchProcess):
                descendant.kill()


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
    from tests.cli_helpers import parse_wgsextract
    from wgsextract_cli.core.config import settings

    install_cached_build_parser(monkeypatch)
    monkeypatch.setitem(settings, "keep_awake", True)
    args, _ = parse_wgsextract("reads", "extract", "--region", "y")
    assert args.keep_awake is True
    args, _ = parse_wgsextract("--no-keep-awake", "reads", "extract", "--region", "y")
    assert args.keep_awake is False
    args, _ = parse_wgsextract("reads", "extract", "--region", "y", "--no-keep-awake")
    assert args.keep_awake is False


@needs_htslib
def test_tiny_extract_succeeds_with_unavailable_inhibitor(
    tmp_path, monkeypatch, reuse_tool_versions
):
    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)
    bam = _write_tiny_y_bam(tmp_path / "tiny.bam")
    original_which = awake.shutil.which
    monkeypatch.setattr(
        awake.shutil,
        "which",
        lambda name: (
            None if name in ("caffeinate", "systemd-inhibit") else original_which(name)
        ),
    )
    # Only the inhibitor launch is unavailable; actual samtools still executes.
    code, _stdout, stderr = run_cli_in_process(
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
    assert code == 0, stderr
    assert (tmp_path / "o" / "tiny_Y.bam").is_file()
