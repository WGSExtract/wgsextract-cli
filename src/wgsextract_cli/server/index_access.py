"""Check where an adjacent Library index would be written."""

import os
import stat
from pathlib import Path

from wgsextract_cli.core.alignment.publication import retired_alignment_indexes
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.variant_index_paths import short_index_sibling

from .path_guard import PathGuard


def index_access_problem(path: Path, kind: str, guard: PathGuard) -> str | None:
    suffixes = {
        "bam": (".bai", ".csi"),
        "cram": (".crai",),
        "bcf": (".csi", ".tbi"),
        "vcf": (".tbi", ".csi"),
        "cfasta": (".fai", ".gzi")
        if path.name.lower().endswith((".gz", ".bgz"))
        else (".fai",),
        "hfasta": (".fai", ".gzi")
        if path.name.lower().endswith((".gz", ".bgz"))
        else (".fai",),
    }
    if not guard.allows_adjacent_index_write(path):
        return "The file's folder isn't allowed for writes by this app."
    if not os.access(path.parent, os.W_OK):
        return "The file's folder isn't writable. Use a copy in a writable folder to make an index."
    in_roots = guard.allows_in_roots(path.parent)
    for suffix in suffixes[kind]:
        sidecars = (
            (Path(f"{path}{suffix}"),)
            if kind in ("cfasta", "hfasta")
            else (Path(f"{path}{suffix}"), path.with_suffix(suffix))
        )
        for sidecar in sidecars:
            try:
                info = sidecar.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return "The existing index couldn't be inspected."
            sidecar_allowed = (
                guard.allows_in_roots(sidecar) if in_roots else guard.allows(sidecar)
            )
            if (
                not sidecar_allowed
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
            ):
                return "An index name beside this file is already used by a link or other nonstandard file."
    try:
        if kind in {"bam", "cram"}:
            retired_alignment_indexes(path)
        elif kind in ("cfasta", "hfasta"):
            return None
        elif any(
            (short := path.with_suffix(extension)).is_file()
            and short_index_sibling(path, short)
            for extension in (".tbi", ".csi")
        ):
            return "An index name beside this file may also belong to another file."
    except (OSError, WGSExtractError):
        return "Index ownership beside this file could not be confirmed."
    return None
