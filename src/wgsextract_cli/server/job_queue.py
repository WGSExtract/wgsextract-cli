"""Scheduler and live batch membership; job records persist independently."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING

from .job_paths import folders_overlap

if TYPE_CHECKING:
    from .job_record import Job
    from .jobs import JobManager


@dataclass(eq=False)
class AnalysisBatch:
    ready: bool = False


def publish_batch(manager: JobManager, batch: AnalysisBatch) -> None:
    with manager._lock:
        batch.ready = True
        pump(manager)


def pump(manager: JobManager) -> None:
    """Reserve work from either lane, under the manager lock."""
    jobs = manager._jobs
    active = [jobs[id] for id in manager._active if jobs[id].kind != "query"]
    counts = Counter(job.is_download for job in active)
    limits = {False: manager.max_jobs, True: manager.max_downloads}
    busy = set().union(*(manager._writes.get(job.id, ()) for job in active))
    for job_id in list(manager._queue):
        if manager._shutdown.requested.is_set():
            break
        job = jobs[job_id]
        if job.batch is not None and not job.batch.ready:
            continue
        lane = job.is_download
        folders = manager._writes.get(job.id, frozenset())
        if counts[lane] >= limits[lane] or folders_overlap(folders, busy):
            continue
        manager._queue.remove(job_id)
        if manager._start(job):
            counts[lane] += 1
            busy |= folders


def cancel_after_missing_data(manager: JobManager, job: Job) -> None:
    """Cancel only still-queued peers, before the next dispatch can start them."""
    if job.batch is None or job.status != "failed" or not job.error:
        return
    if job.error.get("code") != PUBLIC_DATA_MISSING:
        return
    reason = job.error.get("message", "Required public reference data is missing.")
    for job_id in list(manager._queue):
        sibling = manager._jobs[job_id]
        if sibling.batch is job.batch:
            manager._queue.remove(job_id)
            manager._finish(
                sibling,
                "cancelled",
                error_record={
                    "kind": "cancelled",
                    "code": PUBLIC_DATA_MISSING,
                    "message": f"Cancelled before starting because this batch needs public data. {reason}",
                },
            )
