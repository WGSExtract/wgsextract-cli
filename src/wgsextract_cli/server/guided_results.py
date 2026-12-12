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
        "reads/extract",
        "consensus/dfasta",
    }
)


def _input_paths(op: str, params: Mapping[str, object]) -> tuple[str, ...]:
    fields: tuple[str, ...] = ("input",)
    if op == "bam/to-ubam" and params.get("input") is None:
        fields = ("r1", "r2") if params.get("r2") is not None else ("r1",)
    paths = []
    for field in fields:
        path = params.get(field)
        if not isinstance(path, str) or not path:
            return ()
        paths.append(path)
    return tuple(paths)


def _resolve_sources(paths: tuple[str, ...], resolve: PathResolver) -> tuple[str, ...]:
    sources = []
    for path in paths:
        if (source := resolve(path, None)) is None:
            return ()
        sources.append(source)
    return tuple(sources)


def source_paths(job: Job, resolve: PathResolver) -> tuple[str, ...]:
    if job.status != "succeeded" or job.op not in GUIDED_OPERATIONS or not job.result:
        return ()
    metrics = job.result.get("metrics")
    multisample = metrics.get("vcf_multisample") if isinstance(metrics, dict) else None
    # A filesystem identity does not identify a sample within a shared VCF.
    if selects_sample(job) or multisample is True:
        return ()
    if job.op in {"bam/to-cram", "bam/to-bam"} and any(
        job.params.get(field) for field in ("region", "gene")
    ):
        return ()
    if job.op == "reads/extract" and job.params.get("region") != "ymt":
        return ()
    paths = _input_paths(job.op, job.params)
    sources = _resolve_sources(paths, resolve)
    if multisample is not False and any(map(is_vcf_path, paths + sources)):
        return ()
    return sources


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
    *,
    params: Mapping[str, object],
) -> bool:
    if job["op"] == "reads/extract" and params.get("region") != "ymt":
        return False
    result = job.get("result") or {}
    inputs, outputs = result.get("inputs"), result.get("outputs")
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        return False
    paths = _resolve_sources(_input_paths(job["op"], params), resolve)
    if source.path not in paths:
        return False
    is_report = job["op"] in _REPORT_OPERATIONS
    for path in paths:
        live = source if path == source.path else FileRecord.describe(path, "input")
        if not any(
            isinstance(record, dict)
            and _record_path(record, resolve) == path
            and _matches(record, live)
            and (
                not is_report
                or (
                    live.kind not in _ALIGNMENT_KINDS
                    and record.get("kind") not in _ALIGNMENT_KINDS
                )
                or verify_alignment(record, resolve)
            )
            for record in inputs
        ):
            return False
    input_paths = {os.path.normcase(path) for path in paths}
    found = False
    for record in outputs:
        if not isinstance(record, dict):
            return False
        artifact = record.get("artifact")
        if isinstance(artifact, dict) and artifact.get("retained") is False:
            continue
        output = _record_path(record, resolve)
        if output is None or os.path.normcase(output) in input_paths:
            return False
        if not _matches(record, FileRecord.describe(output, "output")):
            return False
        found = True
    return found
