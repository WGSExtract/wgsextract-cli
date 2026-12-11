"""Job ID checks and reservations on a job manager, under the manager lock."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from typing import TYPE_CHECKING

from . import job_paths
from .request_validation import RequestError

if TYPE_CHECKING:
    from .job_record import JobSnapshot
    from .jobs import JobManager


def check_job_id(manager: JobManager, job_id: str) -> None:
    """Reject invalid IDs and existing jobs before validating a submission."""
    job_paths.require_uuid4(job_id)
    with manager._lock:
        check_memory_id(manager, job_id)
    manager.history.check_saved_id(job_id)


@contextlib.contextmanager
def reserve_job_id(manager: JobManager, job_id: str) -> Iterator[None]:
    """Reserve ``job_id`` while preparing a submission; release on exit."""
    job_paths.require_uuid4(job_id)
    with manager._lock:
        check_memory_id(manager, job_id)
        manager._submitting.add(job_id)
    try:
        manager.history.check_saved_id(job_id)
        yield
    finally:
        with manager._lock:
            manager._submitting.discard(job_id)
            manager._lock.notify_all()


def is_submitting(manager: JobManager, job_id: str) -> bool:
    with manager._lock:
        return os.path.normcase(job_id) in manager._submitting


def unknown_job(manager: JobManager, job_id: str) -> RequestError:
    """404 for a job the manager doesn't know, or 409 while it is still
    being submitted under a reserved ID."""
    if is_submitting(manager, job_id):
        return RequestError(
            409, "job_submitting", "Job submission is still in progress."
        )
    return RequestError(404, "unknown_job", f"No job {job_id!r}.")


def require_job(manager: JobManager, job_id: str) -> JobSnapshot:
    """The job, else the ``unknown_job`` error. The reservation is checked
    first: admission adds a job before it releases the reservation, so a job
    admitted between the two lookups is found instead of reported missing."""
    missing = unknown_job(manager, job_id)
    job = manager.get(job_id)
    if job is None:
        raise missing
    return job


def check_memory_id(manager: JobManager, job_id: str) -> None:
    if (
        job_id in manager._jobs
        or job_id in manager._submitting
        or job_id in manager._removing
    ):
        raise RequestError(409, "job_id_in_use", "Job ID is already in use.")


def claim_submission_id(manager: JobManager, job_id: str, *, reserved: bool) -> bool:
    """Check ``job_id`` under the manager lock before a submission takes it, and
    whether another submission is in progress. A ``reserved`` ID must still be
    held by ``reserve_job_id``."""
    if not reserved:
        check_memory_id(manager, job_id)
        return bool(manager._submitting)
    if (
        job_id in manager._jobs
        or job_id in manager._removing
        or job_id not in manager._submitting
    ):
        raise RequestError(409, "job_id_in_use", "Job ID is already in use.")
    return len(manager._submitting) > 1
