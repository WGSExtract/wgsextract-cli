"""Transient links from a live realignment to its unchanged input file."""

import stat
from pathlib import Path

from .job_record import Job
from .library import file_stamp
from .library_lineage import lineage_path_resolver

SourceStamp = tuple[Path, tuple[int, ...]]


def realign_source(job: Job, roots: list[str] | None) -> SourceStamp | None:
    if job.op != "realign" or not roots:
        return None
    requested = job.params.get("input")
    if not isinstance(requested, str):
        return None
    canonical = lineage_path_resolver(roots)(requested, None)
    if canonical is None:
        return None
    path = Path(canonical)
    try:
        info = path.lstat()
    except OSError:
        return None
    return (path, file_stamp(info)) if stat.S_ISREG(info.st_mode) else None
