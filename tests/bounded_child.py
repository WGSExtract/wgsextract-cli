"""Run a child process that cannot outlive the test that started it.

The timeout guard ends a stuck worker with ``os._exit``, which skips the cleanup
in :mod:`subprocess` and leaves a hung child running (#2977).
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import psutil
import pytest

from tests.timeout_guard import remaining_test_time

_STOP_SECONDS = 15.0


def _stop(process: subprocess.Popen[str], seconds: float) -> tuple[str, str]:
    """Kill the child with its descendants, reap it and return its last output."""
    tree: list[psutil.Process] = []
    try:
        tree = psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        pass
    process.kill()
    for child in tree:
        try:
            child.kill()
        except psutil.Error:
            pass
    try:
        return process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:  # Something else still holds the pipes.
        process.poll()
        return "", ""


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
    process = subprocess.Popen(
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
        stdout, stderr = _stop(process, stop / 2)
        pytest.fail(
            f"{' '.join(command)} did not finish in {limit:.1f} s and was stopped\n"
            f"{stdout}{stderr}"
        )
    except BaseException:
        _stop(process, stop / 2)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
