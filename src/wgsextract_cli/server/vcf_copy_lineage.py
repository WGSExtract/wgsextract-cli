"""Find a recorded sorted copy of a VCF from the job history (#2888).

Matches daemon/internal/library/vcf_readiness.go:recordedVCFSortCopyCovers: a
succeeded ``vcf/sort`` job must name this source and its sibling sorted copy, and
both recorded fingerprints must match the files on disk now. Completion time
alone never counts.
"""

import json
import os
from pathlib import Path

from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.vcf_repair import copy_companions, sort_destination


def _same_file(recorded: object, path: Path) -> bool:
    if not isinstance(recorded, str) or not os.path.isabs(recorded):
        return False
    return os.path.normcase(os.path.realpath(recorded)) == os.path.normcase(
        os.path.realpath(path)
    )


def _recorded(records: object, path: Path, expected: str) -> bool:
    if not isinstance(records, list):
        return False
    for record in records:
        if (
            isinstance(record, dict)
            and record.get("fingerprint") == expected
            and (
                _same_file(record.get("path"), path)
                or _same_file(record.get("canonical_path"), path)
            )
        ):
            return True
    return False


def _indexed(copy: Path) -> bool:
    try:
        copy_mtime = copy.stat().st_mtime_ns
    except OSError:
        return False
    for index in copy_companions(copy):
        try:
            if index.stat().st_mtime_ns >= copy_mtime:
                return True
        except OSError:
            continue
    return False


def recorded_sorted_copy(source: Path, jobs_dir: Path | None) -> Path | None:
    """The sorted, indexed copy a recorded ``vcf/sort`` job made of ``source`` as it is now."""
    if jobs_dir is None:
        return None
    copy = sort_destination(source)
    if not copy.is_file() or not _indexed(copy):
        return None
    source_fp = fingerprint(source)
    copy_fp = fingerprint(copy)
    if source_fp is None or copy_fp is None:
        return None
    try:
        records = sorted(jobs_dir.glob("*.json"))
    except OSError:
        return None
    for record_path in records:
        try:
            text = record_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if '"vcf/sort"' not in text:
            continue
        try:
            job = json.loads(text)
        except ValueError:
            continue
        if (
            not isinstance(job, dict)
            or job.get("op") != "vcf/sort"
            or job.get("status") != "succeeded"
        ):
            continue
        result = job.get("result")
        if not isinstance(result, dict):
            continue
        if _recorded(result.get("outputs"), copy, copy_fp) and _recorded(
            result.get("inputs"), source, source_fp
        ):
            return copy
    return None


def sorted_copy_in_use(copy: Path) -> str:
    return f"{copy.name} is a sorted, indexed copy of this file. Use that copy instead."
