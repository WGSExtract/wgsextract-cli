"""Keep-awake and memory-pressure guards for unattended benchmark runs (#3112)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import longrun_guards as guards

GIB = 1 << 30


def _executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake /proc and cgroup tree with stage PID 42 in an 8 GiB lease."""
    group = tmp_path / "cgroup" / "leases" / "job"
    group.mkdir(parents=True)
    (tmp_path / "42").mkdir()
    (tmp_path / "42" / "cgroup").write_text("0::/leases/job\n", encoding="utf-8")
    for name, text in {
        "memory.high": "max\n",
        "memory.max": f"{8 * GIB}\n",
        "memory.current": f"{int(7.3 * GIB)}\n",
        "memory.events": "low 0\nhigh 0\nmax 1234\noom 0\n",
    }.items():
        (group / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(guards.sys, "platform", "linux")
    monkeypatch.setattr(guards, "PROC", tmp_path)
    monkeypatch.setattr(guards, "CGROUPS", tmp_path / "cgroup")
    monkeypatch.setattr(guards, "process_tree", lambda _pid: {42: 1024})
    return group


def _stall(path: Path, seconds: float) -> None:
    path.write_text(
        "some avg10=99.00 avg60=99.00 avg300=99.00 total=999999999\n"
        f"full avg10=0.00 avg60=0.00 avg300=0.00 total={int(seconds * 1e6)}\n",
        encoding="utf-8",
    )


def test_sustained_stalls_at_the_lease_cap_alert_once_an_hour(linux: Path) -> None:
    alerts: list[str] = []
    monitor = guards.MemoryMonitor(42, alerts.append)
    due = []
    for now in range(0, 7201, 10):
        _stall(linux / "memory.pressure", now * 0.43)
        monitor.sample(now)
        if len(alerts) > len(due):
            due.append(now)
    assert due == [600, 4200]
    assert alerts[0] == (
        "stalled on memory 43% of the last 10 min "
        "(7.3 of 8.0 GiB cap in use, limit hit 1234 times)"
    )


def test_short_or_light_stalls_do_not_alert(linux: Path) -> None:
    alerts: list[str] = []
    monitor = guards.MemoryMonitor(42, alerts.append)
    stalled = 0.0
    for now in range(0, 7200, 10):
        # Five heavy minutes, then five below the threshold.
        stalled += 10 * (0.9 if now % 600 < 300 else 0.15)
        _stall(linux / "memory.pressure", stalled)
        monitor.sample(now)
    assert not alerts


def test_cap_on_a_parent_cgroup_is_named(linux: Path) -> None:
    (linux / "memory.max").write_text("max\n", encoding="utf-8")
    parent = linux.parent
    (parent / "memory.max").write_text(f"{10 * GIB}\n", encoding="utf-8")
    (parent / "memory.current").write_text(f"{9 * GIB}\n", encoding="utf-8")
    alerts: list[str] = []
    monitor = guards.MemoryMonitor(42, alerts.append)
    for now in range(0, 601, 60):
        _stall(linux / "memory.pressure", now)
        monitor.sample(now)
    assert len(alerts) == 1
    assert "9.0 of 10.0 GiB cap in use" in alerts[0]


def test_host_pressure_covers_a_run_without_cgroup_accounting(linux: Path) -> None:
    (linux / "memory.max").write_text("max\n", encoding="utf-8")
    pressure = guards.PROC / "pressure"
    pressure.mkdir()
    alerts: list[str] = []
    monitor = guards.MemoryMonitor(42, alerts.append)
    for now in range(0, 601, 60):
        _stall(pressure / "memory", now)
        monitor.sample(now)
    assert len(alerts) == 1
    assert "the host is short of memory" in alerts[0]


def test_sustained_mac_swapping_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = 0
    monkeypatch.setattr(guards.sys, "platform", "darwin")
    monkeypatch.setattr(guards, "process_tree", lambda _pid: {42: 6 << 20})
    monkeypatch.setattr(
        guards,
        "_output",
        lambda *_command: (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            f"Swapins:       {pages}.\nSwapouts:      {pages}.\n"
        ),
    )
    monkeypatch.setenv("COMPUTE_LEASE_MEM", "8192")
    alerts: list[str] = []
    monitor = guards.MemoryMonitor(42, alerts.append)
    for now in range(0, 601, 60):
        pages = now * 640  # 10 MiB/s each way
        monitor.sample(now)
    assert alerts == [
        "this Mac swapped 20 MiB/s for the last 10 min "
        "(stage uses 6.0 GiB; its lease is 8.0 GiB)"
    ]


def test_lease_checks_leave_small_and_well_sized_leases_alone() -> None:
    assert guards.lease_problem(1536, 2048) is None
    assert guards.lease_problem(60, 512) is None
    assert "is below" in (guards.lease_problem(1536, 1024) or "")
    assert guards.lease_problem(1536, 6144, max_factor=4) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inhibitor executables")
def test_refused_ssh_sleep_lock_falls_back_to_a_user_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = tmp_path / "calls"
    _executable(
        tmp_path / "systemd-inhibit",
        f'echo "inhibit $1" >> "{calls}"\n[ -n "$IN_UNIT" ] || exit 1\n'
        'while [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"\n',
    )
    _executable(
        tmp_path / "systemd-run",
        'while [ "${1#-}" != "$1" ]; do shift; done\nIN_UNIT=1 exec "$@"\n',
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(guards.sys, "platform", "linux")
    monkeypatch.setattr(guards, "PROC", tmp_path)
    awake = guards.KeepAwake()
    try:
        assert awake.acquire("bench") == "sleep"
        assert (
            calls.read_text(encoding="utf-8").splitlines()
            == ["inhibit --what=sleep:idle"] * 2
        )
    finally:
        awake.release()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inhibitor executables")
def test_wsl_keeps_the_windows_host_awake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "script"
    _executable(
        tmp_path / "powershell.exe",
        f'for arg; do :; done\nprintf %s "$arg" > "{script}"\n'
        "printf 'held\\r\\n'\nexec cat\n",
    )
    (tmp_path / "version").write_text(
        "Linux version 6.6 (Microsoft@Microsoft.com)", encoding="utf-8"
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(guards.sys, "platform", "linux")
    monkeypatch.setattr(guards, "PROC", tmp_path)
    awake = guards.KeepAwake()
    try:
        assert awake.acquire("bench") == "automatic Windows sleep"
        text = script.read_text(encoding="utf-8")
        assert "SetThreadExecutionState([uint32]2147483649)" in text
        assert '"' not in text
    finally:
        awake.release()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inhibitor executables")
def test_missing_or_silent_sleep_helper_does_not_block_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guards.sys, "platform", "darwin")
    awake = guards.KeepAwake()
    with monkeypatch.context() as patch:
        patch.setattr(guards.shutil, "which", lambda _name: None)
        assert awake.acquire("bench") is None
    _executable(tmp_path / "caffeinate", "exec cat\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert awake.acquire("bench", timeout=0.05) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ps")
def test_process_tree_includes_children_in_their_own_session() -> None:
    parent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess; child = subprocess.Popen(['cat'], "
            "stdin=subprocess.PIPE, start_new_session=True); "
            "print(child.pid, flush=True); input()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=True,
    )
    with parent:
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        assert {parent.pid, child} <= guards.process_tree(parent.pid).keys()
        assert os.getpid() not in guards.process_tree(parent.pid)
        parent.communicate("\n", timeout=5)
