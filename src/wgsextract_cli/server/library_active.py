"""Transient links from a live realignment to its unchanged input file."""

import stat
from collections.abc import Iterable, Mapping
from pathlib import Path

from .job_record import Job
from .library import file_stamp
from .library_lineage import lineage_path_resolver

SourceStamp = tuple[Path, tuple[int, ...]]


def preferred_active_sources(
    sources: Mapping[str, SourceStamp], jobs: Mapping[str, Job]
) -> dict[SourceStamp, str]:
    # Assign running jobs after queued ones, preserving the admission order within a lane.
    return {
        sources[job]: job
        for job in sorted(
            sources, key=lambda identifier: jobs[identifier].status == "running"
        )
    }


def realign_source(
    job: Job, roots: list[str] | None, *, allowed_files: Iterable[str] = ()
) -> SourceStamp | None:
    if job.op != "reads/realign" or not roots:
        return None
    requested = job.params.get("input")
    if not isinstance(requested, str):
        return None
    canonical = lineage_path_resolver(roots, files=allowed_files)(requested, None)
    if canonical is None:
        return None
    path = Path(canonical)
    try:
        info = path.lstat()
    except OSError:
        return None
    return (path, file_stamp(info)) if stat.S_ISREG(info.st_mode) else None
