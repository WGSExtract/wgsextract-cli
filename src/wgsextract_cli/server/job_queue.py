"""Scheduler and live batch membership; job records persist independently."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING

from .job_paths import folders_overlap
from .transport import JobQueue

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


def describe_queue(manager: JobManager) -> dict[str, JobQueue]:
    """Explain current blockers and positions within each lane, under the lock."""
    jobs = manager._jobs
    active = [jobs[id] for id in manager._active if jobs[id].kind != "query"]
    analysis = [job for job in active if not job.is_download]
    downloads = [job for job in active if job.is_download]
    positions: Counter[bool] = Counter()
    waiting: dict[str, JobQueue] = {}
    for job_id in manager._queue:
        job = jobs[job_id]
        lane = job.is_download
        positions[lane] += 1
        position = positions[lane]
        if manager._shutdown.requested.is_set():
            waiting[job_id] = {"position": position, "reason": "stopping"}
        elif job.batch is not None and not job.batch.ready:
            waiting[job_id] = {"position": position, "reason": "batch_pending"}
        else:
            folders = manager._writes.get(job_id, frozenset())
            blocker = next(
                (
                    other.id
                    for other in active
                    if folders_overlap(folders, manager._writes.get(other.id, ()))
                ),
                None,
            )
            peers, limit = (
                (downloads, manager.max_downloads)
                if lane
                else (analysis, manager.max_jobs)
            )
            if blocker is not None:
                waiting[job_id] = {
                    "position": position,
                    "reason": "output_folder",
                    "blocking_job": blocker,
                }
            elif len(peers) >= limit:
                entry: JobQueue = {
                    "position": position,
                    "reason": "download_slot" if lane else "analysis_slot",
                }
                if len(peers) == 1:
                    entry["blocking_job"] = peers[0].id
                waiting[job_id] = entry
    return waiting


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
