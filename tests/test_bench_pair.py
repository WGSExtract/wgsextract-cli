"""Regression tests for scripts/bench_pair.py process-tree cleanup."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from scripts import bench_pair

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process-group teardown verification",
)


def _pid_alive(pid: int) -> bool:
    """Return True while ``pid`` is running (absent or zombie is dead)."""
    try:
        proc = psutil.Process(pid)
        return bool(proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _cleanup_pid(pid: int | None) -> None:
    if pid is None:
        return
    try:
        proc = psutil.Process(pid)
        if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
            proc.kill()
            proc.wait(timeout=2.0)
    except psutil.Error:
        pass


def _wait_for_pid_file(pid_file: Path, *, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw:
                return int(raw)
        time.sleep(0.02)
    raise AssertionError(f"grandchild did not write PID file within {timeout}s")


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


def test_bench_pair_kills_orphan_when_killpg_probe_raises_eperm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EPERM from killpg(pgid, 0) on an orphaned group must still escalate to SIGKILL."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    pid_file = tmp_path / "eperm_grandchild.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=True)
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    grandchild_pid: int | None = None
    try:
        grandchild_pid = _wait_for_pid_file(pid_file)
        assert _pid_alive(grandchild_pid)

        signals_seen: list[int] = []

        def fake_killpg(pgid: int, sig: int) -> None:
            assert pgid == proc.pid
            signals_seen.append(sig)
            if sig == 0:
                raise PermissionError("macOS EPERM on orphaned process group")
            if sig == signal.SIGTERM:
                proc.terminate()
                return
            if sig == sigkill:
                proc.kill()
                _cleanup_pid(grandchild_pid)
                return

        monkeypatch.setattr(os, "killpg", fake_killpg)
        bench_pair._terminate_process_tree(proc, grace_seconds=0.05)

        assert sigkill in signals_seen
        assert not _pid_alive(grandchild_pid)
    finally:
        _cleanup_pid(grandchild_pid)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5.0)


@pytest.mark.parametrize("post_kill_exc", [PermissionError, ProcessLookupError])
def test_bench_pair_waits_for_dying_orphan_after_sigkill_when_killpg_reports_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_kill_exc: type[OSError],
) -> None:
    """Wait for captured descendants even when killpg(0) stops reporting the group right after SIGKILL."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    pid_file = tmp_path / f"dying_orphan_{post_kill_exc.__name__}.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=True)
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    grandchild_pid: int | None = None
    delayed_kill: threading.Timer | None = None
    try:
        grandchild_pid = _wait_for_pid_file(pid_file)
        assert _pid_alive(grandchild_pid)

        sigkill_sent = False

        def fake_killpg(pgid: int, sig: int) -> None:
            nonlocal delayed_kill, sigkill_sent
            assert pgid == proc.pid
            if sig == signal.SIGTERM:
                proc.terminate()
                return
            if sig == sigkill:
                sigkill_sent = True
                proc.kill()
                # Simulate a dying orphaned descendant taking ~150ms under load
                # to finish exiting after SIGKILL is delivered.
                delayed_kill = threading.Timer(
                    0.15, _cleanup_pid, args=(grandchild_pid,)
                )
                delayed_kill.start()
                return
            if sig == 0 and sigkill_sent:
                raise post_kill_exc("macOS stopped reporting dying group")

        monkeypatch.setattr(os, "killpg", fake_killpg)
        bench_pair._terminate_process_tree(proc, grace_seconds=0.05)

        assert sigkill_sent
        assert not _pid_alive(grandchild_pid)
    finally:
        if delayed_kill is not None:
            delayed_kill.cancel()
            delayed_kill.join(timeout=2.0)
        _cleanup_pid(grandchild_pid)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5.0)
