"""Starting and stopping job worker processes."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from typing import Any

from wgsextract_cli.core.process_registry import ProcessRegistry, terminate_trees

_windows_workers = ProcessRegistry()


def spawn_worker(command: Sequence[str], **kwargs: Any) -> subprocess.Popen[str]:
    """Keep workers separate from terminal signals, and own Windows descendants."""
    if sys.platform == "win32":
        return _windows_workers.spawn("server-worker", command, **kwargs)
    return subprocess.Popen(command, start_new_session=True, **kwargs)


def release_worker(worker: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        if _windows_workers.has_live_windows_job(worker):
            terminate_trees([worker])
        _windows_workers.unregister_process("server-worker", worker)


# Signals another process sends to stop work, such as a service manager stopping the
# app: the job did not fail and can run again.
_STOP_SIGNALS = {
    int(getattr(signal, name))
    for name in ("SIGTERM", "SIGHUP", "SIGINT")
    if hasattr(signal, name)
}


def unexpected_exit(code: int | None) -> tuple[bool, str]:
    """Describe a worker that exited without a result: (interrupted, message)."""
    if code is None or code >= 0:
        return (
            False,
            f"The worker exited ({code}) without a result; its log has details.",
        )
    try:
        name = signal.Signals(-code).name
    except ValueError:
        name = f"signal {-code}"
    if -code in _STOP_SIGNALS:
        return True, (
            f"Stopped by {name} before writing a result, for example because "
            "WGS Extract or the computer shut down. Run it again."
        )
    if -code == getattr(signal, "SIGKILL", None):
        return False, (
            "The worker was killed (SIGKILL) before writing a result, possibly "
            "because the computer ran out of memory; its log has details."
        )
    return False, f"The worker stopped on {name} without a result; its log has details."


def kill_tree(pid: int) -> None:
    import psutil

    with contextlib.suppress(psutil.Error):
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            with contextlib.suppress(psutil.Error):
                child.kill()
        parent.kill()


def kill_worker(worker: subprocess.Popen[str]) -> None:
    """Kill a worker and everything it started."""
    if sys.platform == "win32":
        terminate_trees([worker])
        return
    pid = worker.pid
    kill_tree(pid)
    # It leads its own process group: this also stops what has left its tree.
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)


def stop_worker(
    process: subprocess.Popen[str],
    stdin_lock: threading.Lock,
    job_id: str,
    timeout: float,
) -> None:
    """Close the control pipe to request cancellation; bound startup waits too."""
    deadline = time.monotonic() + timeout
    if stdin_lock.acquire(timeout=timeout):
        try:
            if process.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    process.stdin.close()
        finally:
            stdin_lock.release()
    try:
        process.wait(max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            logging.warning("Job %s did not stop; killing its worker.", job_id)
            kill_worker(process)


def discard_worker(worker: subprocess.Popen[str], timeout: float) -> None:
    """Kill a worker still waiting for its request, close its pipes and reap
    it."""
    kill_worker(worker)
    try:
        worker.wait(timeout)
    except subprocess.TimeoutExpired:
        logging.warning(f"Worker {worker.pid} did not stop after being killed.")
    for pipe in (worker.stdin, worker.stdout):
        if pipe is not None:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()
