"""Run a child process that cannot outlive the test that started it.

The timeout guard ends a stuck worker with ``os._exit``, which skips the cleanup
in :mod:`subprocess` and leaves a hung child running (#2977).

The child is contained from its start: in its own session on POSIX, and in a job
object on Windows, assigned while the child is still suspended. Stopping that
container reaches a descendant whose parent already exited. On POSIX, a
descendant that moved to a session of its own is reached only while the direct
child still runs.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from tests.timeout_guard import remaining_test_time
from wgsextract_cli.core.process_registry import (
    ProcessRegistry,
    close_pipes,
    terminate_trees,
)

_STOP_SECONDS = 15.0


def run_child(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``command``, failing the test in time to kill and reap a hung child."""
    remaining = remaining_test_time()
    # Killing and reaping needs a share of a short budget too.
    stop = _STOP_SECONDS if remaining is None else min(_STOP_SECONDS, remaining / 4)
    limit = None if remaining is None else remaining - stop
    registry = ProcessRegistry()
    process = registry.spawn(
        "test child",
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        stdout, stderr = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        terminate_trees([process])
        try:
            stdout, stderr = process.communicate(timeout=stop / 2)
        except subprocess.TimeoutExpired:  # Something outside still holds the pipes.
            stdout = stderr = ""
        pytest.fail(
            f"{' '.join(command)} did not finish in {limit:.1f} s and was stopped\n"
            f"{stdout}{stderr}"
        )
    finally:
        try:
            terminate_trees([process])
        finally:
            close_pipes(process)
            registry.unregister_process("test child", process, wait_for_tree=False)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
