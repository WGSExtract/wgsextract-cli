"""Blocking waits on a job manager's jobs, under the manager lock."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .job_record import JobSnapshot
    from .jobs import JobManager
    from .transport import JobEvent


def wait_for_job(
    manager: JobManager, job_id: str, timeout: float
) -> JobSnapshot | None:
    """The job once finished, or as it is after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    job = manager._get(job_id)
    with manager._lock:
        while job is not None and (not job.done or job.id in manager._finishing):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            manager._lock.wait(remaining)
        return manager._snapshot(job) if job is not None else None


def job_events(
    manager: JobManager, job_id: str, after: int, timeout: float
) -> tuple[list[JobEvent], bool]:
    """Events with ``seq`` above ``after``, waiting up to ``timeout`` for
    one; and whether the job has finished."""
    deadline = time.monotonic() + timeout
    job = manager._get(job_id)
    with manager._lock:
        if job is None:
            return [], True
        while True:
            new = job.events_after(after)
            remaining = deadline - time.monotonic()
            if new or job.done or remaining <= 0:
                return new, job.done
            manager._lock.wait(remaining)
