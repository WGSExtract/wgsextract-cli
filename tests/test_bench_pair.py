"""Regression tests for scripts/bench_pair.py process-tree cleanup."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import psutil
import pytest

from scripts import bench_pair

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process-group teardown verification",
)

_MAX_POSIX_PID = 0x7FFFFFFF


def _proc_alive(proc: psutil.Process) -> bool:
    """Return True while the identity-bound ``proc`` is running (absent or zombie is dead)."""
    try:
        return bool(proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _cleanup_proc(proc: psutil.Process | None) -> None:
    if proc is None:
        return
    try:
        if _proc_alive(proc):
            proc.kill()
            proc.wait(timeout=2.0)
    except psutil.Error:
        pass


def _wait_for_group_member(
    pid_file: Path, pgid: int, *, timeout: float = 5.0
) -> psutil.Process:
    """Wait for ``pid_file`` and return an identity-bound, group-verified handle."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw:
                pid = int(raw)
                assert 1 < pid <= _MAX_POSIX_PID
                proc = psutil.Process(pid)
                proc.create_time()
                if sys.platform != "win32":
                    assert os.getpgid(pid) == pgid
                assert proc.is_running()
                return proc
        time.sleep(0.005)
    raise AssertionError(f"grandchild did not write PID file within {timeout}s")


def _spawn_stubborn_grandchild_cmd(pid_file: Path, *, ignore_sigterm: bool) -> str:
    """Return a shell command that spawns a grandchild writing its PID then sleeping."""
    del pid_file
    trap_cmd = "trap '' TERM; " if ignore_sigterm else ""
    grandchild = (
        f'{trap_cmd}printf "%s" "$$" > "$BENCH_PID_FILE.tmp" && '
        'mv "$BENCH_PID_FILE.tmp" "$BENCH_PID_FILE" && '
        "exec sleep 60"
    )
    return f"sh -c {shlex.quote(grandchild)} & wait"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleep_calls = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleep_calls += 1
        self.now += max(0.0, seconds)


class _FakePopen:
    def __init__(
        self,
        pid: int,
        *,
        clock: _FakeClock | None = None,
        never_exit: bool = False,
    ) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = None
        self.stderr = None
        self._clock = clock
        self._never_exit = never_exit
        self.wait_timeouts: list[float | None] = []
        self.kill_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        if not self._never_exit:
            self.returncode = -signal.SIGTERM

    def kill(self) -> None:
        self.kill_calls += 1
        if not self._never_exit:
            self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if self._never_exit:
            if timeout is None:
                raise AssertionError("unbounded proc.wait() must not be called")
            if self._clock is not None:
                self._clock.now += max(0.0, timeout)
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        self.returncode = 0
        return 0


class _FakeDescendant:
    def __init__(
        self,
        pid: int,
        *,
        alive_fn: Callable[[], bool] | None = None,
        on_kill: Callable[[], None] | None = None,
        running_after_getpgid: bool = True,
    ) -> None:
        self.pid = pid
        self._alive_fn = alive_fn
        self._on_kill = on_kill
        self._running_after_getpgid = running_after_getpgid
        self.killed = False
        self.events: list[str] = []

    def create_time(self) -> float:
        self.events.append("create_time")
        return 1234.5

    def is_running(self) -> bool:
        self.events.append("is_running")
        if not self._running_after_getpgid:
            return False
        if self._alive_fn is not None:
            return True
        return not self.killed

    def status(self) -> str:
        if self._alive_fn is not None:
            return str(
                psutil.STATUS_RUNNING if self._alive_fn() else psutil.STATUS_ZOMBIE
            )
        return str(psutil.STATUS_ZOMBIE if self.killed else psutil.STATUS_RUNNING)

    def kill(self) -> None:
        self.killed = True
        self.events.append("kill")
        if self._on_kill is not None:
            self._on_kill()


def test_bench_pair_timeout_kills_and_reaps_stubborn_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell timeout escalates SIGTERM -> SIGKILL across the whole process group."""
    monkeypatch.setattr(bench_pair, "_TERM_GRACE_SECONDS", 0.05)
    pid_file = tmp_path / "grandchild.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=True)
    captured: list[psutil.Process] = []

    real_communicate = subprocess.Popen.communicate

    def capturing_communicate(
        self: subprocess.Popen[str],
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        if not captured:
            captured.append(_wait_for_group_member(pid_file, self.pid))
        return real_communicate(self, input=input, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", capturing_communicate)

    try:
        with pytest.raises(subprocess.TimeoutExpired):
            bench_pair._run_managed(
                cmd,
                shell=True,
                cwd=tmp_path,
                env=env,
                timeout=0.05,
                verbose=False,
            )

        assert captured, "grandchild did not start before timeout"
        assert not _proc_alive(captured[0])
    finally:
        for child in captured:
            _cleanup_proc(child)


def test_bench_pair_keyboard_interrupt_kills_grandchild_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt terminates and reaps the spawned shell process tree."""
    monkeypatch.setattr(bench_pair, "_TERM_GRACE_SECONDS", 0.05)
    pid_file = tmp_path / "interrupt_grandchild.pid"
    env = dict(os.environ, BENCH_PID_FILE=str(pid_file))
    cmd = _spawn_stubborn_grandchild_cmd(pid_file, ignore_sigterm=False)
    captured: list[psutil.Process] = []

    real_communicate = subprocess.Popen.communicate

    def interrupting_communicate(
        self: subprocess.Popen[str],
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        for _ in range(500):
            try:
                real_communicate(self, input=input, timeout=0.01)
            except subprocess.TimeoutExpired:
                if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip():
                    captured.append(_wait_for_group_member(pid_file, self.pid))
                    raise KeyboardInterrupt from None
                continue
            raise AssertionError(
                "expected process to still be running before interrupt"
            )
        raise AssertionError("grandchild did not write PID file within 5s")

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupting_communicate)

    try:
        with pytest.raises(KeyboardInterrupt):
            bench_pair._run_managed(
                cmd,
                shell=True,
                cwd=tmp_path,
                env=env,
                timeout=10.0,
                verbose=False,
            )

        assert captured, "grandchild did not start before KeyboardInterrupt"
        assert not _proc_alive(captured[0])
    finally:
        for child in captured:
            _cleanup_proc(child)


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
    grandchild: psutil.Process | None = None
    try:
        grandchild = _wait_for_group_member(pid_file, proc.pid)
        assert _proc_alive(grandchild)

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
                _cleanup_proc(grandchild)
                return

        monkeypatch.setattr(os, "killpg", fake_killpg)
        bench_pair._terminate_process_tree(proc, grace_seconds=0.05)

        assert sigkill in signals_seen
        assert not _proc_alive(grandchild)
    finally:
        _cleanup_proc(grandchild)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5.0)


@pytest.mark.parametrize("post_kill_exc", [PermissionError, ProcessLookupError])
def test_bench_pair_waits_for_dying_orphan_after_sigkill_when_killpg_reports_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_kill_exc: type[OSError],
) -> None:
    """Real-process integration check when killpg(0) stops reporting the group right after SIGKILL."""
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
    grandchild: psutil.Process | None = None
    delayed_kill: threading.Timer | None = None
    try:
        grandchild = _wait_for_group_member(pid_file, proc.pid)
        assert _proc_alive(grandchild)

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
                delayed_kill = threading.Timer(0.05, _cleanup_proc, args=(grandchild,))
                delayed_kill.start()
                return
            if sig == 0 and sigkill_sent:
                raise post_kill_exc("macOS stopped reporting dying group")

        monkeypatch.setattr(os, "killpg", fake_killpg)
        bench_pair._terminate_process_tree(proc, grace_seconds=0.05)

        assert sigkill_sent
        assert not _proc_alive(grandchild)
    finally:
        if delayed_kill is not None:
            delayed_kill.cancel()
            delayed_kill.join(timeout=2.0)
        _cleanup_proc(grandchild)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5.0)


def test_bench_pair_sends_sigkill_on_killpg_eperm_even_with_empty_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EPERM from killpg(pgid, 0) must still escalate to SIGKILL even if descendant snapshot is empty."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    clock = _FakeClock()
    fake_proc = _FakePopen(42000, clock=clock)
    signals_seen: list[int] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        assert pgid == fake_proc.pid
        signals_seen.append(sig)
        if sig == signal.SIGTERM:
            fake_proc.terminate()
            return
        if sig == 0:
            raise PermissionError("macOS EPERM on orphaned group")

    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(psutil, "pids", list)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    bench_pair._terminate_process_tree(
        cast(subprocess.Popen[str], fake_proc), grace_seconds=0.1
    )

    assert sigkill in signals_seen


@pytest.mark.parametrize("sigkill_exc", [None, PermissionError, ProcessLookupError])
def test_bench_pair_kills_captured_descendants_directly(
    monkeypatch: pytest.MonkeyPatch,
    sigkill_exc: type[OSError] | None,
) -> None:
    """Captured identity-bound descendants are killed directly whether killpg(SIGKILL) fails or they left pgid."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    clock = _FakeClock()
    fake_proc = _FakePopen(42001, clock=clock)
    child = _FakeDescendant(42002)
    sigkill_sent = False

    def fake_killpg(pgid: int, sig: int) -> None:
        nonlocal sigkill_sent
        assert pgid == fake_proc.pid
        if sig == signal.SIGTERM:
            fake_proc.terminate()
            return
        if sig == sigkill:
            sigkill_sent = True
            if sigkill_exc is not None:
                raise sigkill_exc("killpg SIGKILL failure")
            return
        if sig == 0 and sigkill_sent:
            raise ProcessLookupError("group gone")

    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(psutil, "pids", lambda: [child.pid])
    monkeypatch.setattr(psutil, "Process", lambda pid: child)
    monkeypatch.setattr(os, "getpgid", lambda pid: fake_proc.pid)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    bench_pair._terminate_process_tree(
        cast(subprocess.Popen[str], fake_proc), grace_seconds=0.05
    )

    assert sigkill_sent
    assert child.killed


@pytest.mark.parametrize("post_kill_exc", [PermissionError, ProcessLookupError])
def test_bench_pair_polls_dying_descendant_until_exit_with_fake_clock(
    monkeypatch: pytest.MonkeyPatch,
    post_kill_exc: type[OSError],
) -> None:
    """Post-SIGKILL loop deterministically polls a dying descendant until exit even when killpg(0) raises."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    clock = _FakeClock()
    fake_proc = _FakePopen(42003, clock=clock)
    exit_at: float | None = None

    def mark_dying() -> None:
        nonlocal exit_at
        if exit_at is None:
            exit_at = clock.now + 0.05

    child = _FakeDescendant(
        42004,
        alive_fn=lambda: exit_at is None or clock.now < exit_at,
        on_kill=mark_dying,
    )
    sigkill_sent = False

    def fake_killpg(pgid: int, sig: int) -> None:
        nonlocal sigkill_sent
        assert pgid == fake_proc.pid
        if sig == signal.SIGTERM:
            fake_proc.terminate()
            return
        if sig == sigkill:
            sigkill_sent = True
            mark_dying()
            return
        if sig == 0 and sigkill_sent:
            raise post_kill_exc("macOS stopped reporting dying group")

    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(psutil, "pids", lambda: [child.pid])
    monkeypatch.setattr(psutil, "Process", lambda pid: child)
    monkeypatch.setattr(os, "getpgid", lambda pid: fake_proc.pid)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    bench_pair._terminate_process_tree(
        cast(subprocess.Popen[str], fake_proc), grace_seconds=0.05
    )

    assert sigkill_sent
    assert exit_at is not None
    assert clock.now >= exit_at
    assert child.status() == psutil.STATUS_ZOMBIE


def test_bench_pair_ignores_reused_or_invalid_pid_during_descendant_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot rejects invalid PIDs and binds create_time() before getpgid() + is_running() re-check."""
    pgid = 42009
    reused = _FakeDescendant(42010, running_after_getpgid=False)
    valid = _FakeDescendant(42011, running_after_getpgid=True)
    call_order: list[str] = []

    def fake_process(pid: int) -> Any:
        if pid == reused.pid:
            return reused
        if pid == valid.pid:
            return valid
        raise AssertionError(f"unexpected PID passed to psutil.Process: {pid!r}")

    def fake_getpgid(pid: int) -> int:
        if pid == valid.pid:
            call_order.append(f"getpgid:{len(valid.events)}")
        return pgid

    monkeypatch.setattr(
        psutil,
        "pids",
        lambda: [0, 1, -5, True, _MAX_POSIX_PID + 1, pgid, reused.pid, valid.pid],
    )
    monkeypatch.setattr(psutil, "Process", fake_process)
    monkeypatch.setattr(os, "getpgid", fake_getpgid)

    snapshot = bench_pair._posix_group_descendants(pgid)

    assert list(snapshot) == [valid.pid]
    assert snapshot[valid.pid] is valid
    assert valid.events == ["create_time", "is_running"]
    assert call_order == ["getpgid:1"]


def test_bench_pair_shared_kill_deadline_warns_on_stuck_survivor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stuck leader and descendant share one bounded kill deadline and log survivors without hanging."""
    sigkill: int | None = getattr(signal, "SIGKILL", None)
    assert sigkill is not None
    clock = _FakeClock(start=10.0)
    fake_proc = _FakePopen(42020, clock=clock, never_exit=True)
    stuck_child = _FakeDescendant(42021, alive_fn=lambda: True)
    sigkill_time: float | None = None

    def fake_killpg(pgid: int, sig: int) -> None:
        nonlocal sigkill_time
        assert pgid == fake_proc.pid
        if sig == sigkill:
            sigkill_time = clock.now

    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(psutil, "pids", lambda: [stuck_child.pid])
    monkeypatch.setattr(psutil, "Process", lambda pid: stuck_child)
    monkeypatch.setattr(os, "getpgid", lambda pid: fake_proc.pid)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    bench_pair._terminate_process_tree(
        cast(subprocess.Popen[str], fake_proc), grace_seconds=0.05
    )

    assert sigkill_time is not None
    assert clock.now - sigkill_time == pytest.approx(bench_pair._KILL_GRACE_SECONDS)
    assert None not in fake_proc.wait_timeouts
    stderr = capsys.readouterr().err
    assert str(fake_proc.pid) in stderr
    assert str(stuck_child.pid) in stderr


def test_detached_worktree_reports_locked_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    wt = tmp_path / "wt-locked"
    try:
        with pytest.raises(RuntimeError, match="locked") as error:
            with bench_pair._detached_worktree(
                repo, "HEAD", tmp_path, "locked"
            ) as work:
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "lock", str(work)], check=True
                )
        assert str(wt) in str(error.value)
    finally:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "worktree",
                "remove",
                "--force",
                "--force",
                str(wt),
            ],
            check=True,
        )


@pytest.mark.parametrize("benchmark_fails", [False, True])
def test_main_preserves_results_and_errors_when_worktree_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    benchmark_fails: bool,
) -> None:
    monkeypatch.setattr(bench_pair, "_git_repo_root", lambda _: tmp_path)

    def git_run(argv, **kwargs):
        removing = "remove" in argv
        return subprocess.CompletedProcess(
            argv, 1 if removing else 0, "", "worktree is locked" if removing else ""
        )

    monkeypatch.setattr(bench_pair.subprocess, "run", git_run)

    def benchmark(**kwargs):
        if benchmark_fails:
            raise RuntimeError("original benchmark failure")
        return bench_pair.BenchSummary(
            "A",
            "B",
            "a",
            "b",
            1,
            0,
            False,
            [],
            [],
            2,
            2,
            2,
            1,
            1,
            1,
            0.5,
            0.5,
            0.5,
            50,
            50,
        )

    monkeypatch.setattr(bench_pair, "run_abba", benchmark)
    output = tmp_path / "results.json"
    assert (
        bench_pair.main(
            [
                "--ref-a",
                "HEAD",
                "--ref-b",
                "HEAD",
                "--cmd",
                "benchmark",
                "--json",
                str(output),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "worktree is locked" in captured.err
    assert "wt-a" in captured.err and "wt-b" in captured.err
    if benchmark_fails:
        assert "original benchmark failure" in captured.err
    else:
        assert json.loads(output.read_text())["median_a"] == 2
        assert "50.00%" in captured.out


@pytest.mark.parametrize("ref_mode", [False, True])
def test_main_keeps_finished_results_when_temporary_cleanup_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref_mode: bool
) -> None:
    from contextlib import contextmanager

    temporary_directory = bench_pair.tempfile.TemporaryDirectory

    @contextmanager
    def busy_directory(*, ignore_cleanup_errors=False, **kwargs):
        with temporary_directory(**kwargs) as directory:
            try:
                yield directory
            finally:
                if not ignore_cleanup_errors:
                    raise PermissionError("Windows still holds a temporary file")

    monkeypatch.setattr(bench_pair.tempfile, "TemporaryDirectory", busy_directory)
    monkeypatch.setattr(bench_pair, "_measure_once", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(bench_pair, "_git_repo_root", lambda _: tmp_path)
    monkeypatch.setattr(
        bench_pair.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    output = tmp_path / "finished.json"
    argv = [
        "--cmd",
        "benchmark",
        "--rounds",
        "1",
        "--warmup",
        "0",
        "--json",
        str(output),
    ]
    if ref_mode:
        argv.extend(["--ref-a", "HEAD", "--ref-b", "HEAD"])
    assert bench_pair.main(argv) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["median_a"] == 1.0
