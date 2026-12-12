"""Regression tests for scripts/bench_pair.py process-tree cleanup."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import bench_pair

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process-group teardown verification",
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _spawn_stubborn_grandchild_cmd(pid_file: Path, *, ignore_sigterm: bool) -> str:
    """Return a shell command that spawns a grandchild writing its PID then sleeping."""
    grandchild = (
        "import os, pathlib, signal, time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_sigterm else "")
        + "pathlib.Path(os.environ['BENCH_PID_FILE']).write_text(str(os.getpid()), encoding='utf-8'); "
        + "time.sleep(60)"
    )
    quoted_py = shlex.quote(sys.executable)
    quoted_code = shlex.quote(grandchild)
    return f"{quoted_py} -c {quoted_code} & wait"


def test_bench_pair_timeout_kills_and_reaps_stubborn_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell timeout escalates SIGTERM -> SIGKILL across the whole process group."""
    monkeypatch.setattr(bench_pair, "_TERM_GRACE_SECONDS", 0.2)
    pid_file = tmp_path / "grandchild.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=True)

    with pytest.raises(subprocess.TimeoutExpired):
        bench_pair._run_managed(
            cmd,
            shell=True,
            cwd=tmp_path,
            env=env,
            timeout=1.0,
            verbose=False,
        )

    assert pid_file.is_file(), "grandchild did not start before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert not _pid_alive(grandchild_pid)


def test_bench_pair_keyboard_interrupt_kills_grandchild_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt terminates and reaps the spawned shell process tree."""
    monkeypatch.setattr(bench_pair, "_TERM_GRACE_SECONDS", 0.2)
    pid_file = tmp_path / "interrupt_grandchild.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=False)

    real_communicate = subprocess.Popen.communicate

    def interrupting_communicate(
        self: subprocess.Popen[str],
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        for _ in range(100):
            try:
                real_communicate(self, input=input, timeout=0.05)
            except subprocess.TimeoutExpired:
                if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip():
                    raise KeyboardInterrupt from None
                continue
            raise AssertionError(
                "expected process to still be running before interrupt"
            )
        raise AssertionError("grandchild did not write PID file within 5s")

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupting_communicate)

    with pytest.raises(KeyboardInterrupt):
        bench_pair._run_managed(
            cmd,
            shell=True,
            cwd=tmp_path,
            env=env,
            timeout=10.0,
            verbose=False,
        )

    assert pid_file.is_file(), "grandchild did not start before KeyboardInterrupt"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert not _pid_alive(grandchild_pid)
