"""Identify reusable guided results from saved job file records."""

import os
from collections.abc import Callable, Mapping

from wgsextract_cli.core.result_files import FileRecord
from wgsextract_cli.core.variant_files import is_vcf_path

from .job_record import Job
from .library_lineage import PathResolver, selects_sample
from .transport import Job as JobView

_REPORT_OPERATIONS = frozenset(
    {"ancestry/admixture", "extract/hirisplex-s", "lineage/y", "lineage/mt"}
)
_ALIGNMENT_KINDS = ("bam", "cram")
GUIDED_OPERATIONS = _REPORT_OPERATIONS | frozenset(
    {
        "bam/to-cram",
        "bam/to-bam",
        "reads/sort",
        "bam/unalign",
        "bam/to-ubam",
        "reads/subset",
    }
)


def source_path(job: Job, resolve: PathResolver) -> str | None:
    if job.status != "succeeded" or job.op not in GUIDED_OPERATIONS or not job.result:
        return None
    metrics = job.result.get("metrics")
    multisample = metrics.get("vcf_multisample") if isinstance(metrics, dict) else None
    # A filesystem identity does not identify a sample within a shared VCF.
    if selects_sample(job) or multisample is True:
        return None
    if job.op in {"bam/to-cram", "bam/to-bam"} and any(
        job.params.get(field) for field in ("region", "gene")
    ):
        return None
    path = job.params.get("input")
    if not isinstance(path, str) or (source := resolve(path, None)) is None:
        return None
    if (is_vcf_path(path) or is_vcf_path(source)) and multisample is not False:
        return None
    return source


def _matches(record: Mapping[str, object], live: FileRecord) -> bool:
    return (
        record.get("exists") is True
        and live.fingerprint is not None
        and record.get("fingerprint") == live.fingerprint
        and record.get("mtime") == live.mtime
        and record.get("size_bytes") == live.size_bytes
    )


def _record_path(record: Mapping[str, object], resolve: PathResolver) -> str | None:
    path, expected = record.get("path"), record.get("canonical_path")
    if isinstance(path, str) and (expected is None or isinstance(expected, str)):
        return resolve(path, expected)
    return None


def available(
    job: JobView,
    source: FileRecord,
    resolve: PathResolver,
    verify_alignment: Callable[[Mapping[str, object], PathResolver], bool],
) -> bool:
    result = job.get("result") or {}
    inputs, outputs = result.get("inputs"), result.get("outputs")
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        return False
    is_report = job["op"] in _REPORT_OPERATIONS
    if not any(
        isinstance(record, dict)
        and _record_path(record, resolve) == source.path
        and _matches(record, source)
        and (
            not is_report
            or (
                source.kind not in _ALIGNMENT_KINDS
                and record.get("kind") not in _ALIGNMENT_KINDS
            )
            or verify_alignment(record, resolve)
        )
        for record in inputs
    ):
        return False
    found = False
    for record in outputs:
        if not isinstance(record, dict):
            return False
        artifact = record.get("artifact")
        if isinstance(artifact, dict) and artifact.get("retained") is False:
            continue
        path = _record_path(record, resolve)
        if path is None or os.path.normcase(path) == os.path.normcase(source.path):
            return False
        if not _matches(record, FileRecord.describe(path, "output")):
            return False
        found = True
    return found
