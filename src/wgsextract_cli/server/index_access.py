"""Check where an adjacent Library index would be written."""

import os
import stat
from pathlib import Path

from .operations import PathGuard


def index_access_problem(path: Path, kind: str, guard: PathGuard) -> str | None:
    if not guard.allows(path.parent):
        return "The file's folder isn't allowed for writes by this app."
    if not os.access(path.parent, os.W_OK):
        return "The file's folder isn't writable. Use a copy in a writable folder to make an index."
    suffixes = {
        "bam": (".bai", ".csi"),
        "cram": (".crai",),
        "bcf": (".csi",),
        "vcf": (".tbi", ".csi"),
    }
    for suffix in suffixes[kind]:
        for sidecar in (Path(f"{path}{suffix}"), path.with_suffix(suffix)):
            try:
                info = sidecar.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return "The existing index couldn't be inspected."
            if (
                not guard.allows(sidecar)
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
            ):
                return "An index name beside this file is already used by a link or other nonstandard file."
    return None
