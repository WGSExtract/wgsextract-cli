"""Project successful job manifests onto the current, visible Library files."""

import os
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import NamedTuple

from .job_record import Job
from .library_browse import canonical_library_scope
from .operations import PathGuard
from .transport import LibraryFile

PathResolver = Callable[[str, str | None], str | None]


def lineage_path_resolver(roots: Iterable[str]) -> PathResolver:
    guard = PathGuard(roots)
    apple_roots = (
        [
            (root, canonical_library_scope(PathGuard([root])).roots[0])
            for root in sorted(guard.roots, key=lambda root: -len(root.parts))
        ]
        if sys.platform == "darwin"
        else []
    )

    def resolve(path: str, expected: str | None) -> str | None:
        try:
            if not os.path.isabs(path) or not guard.allows(path):
                return None
            actual = Path(os.path.realpath(path))
            if expected is not None and os.path.normpath(expected) != os.fspath(actual):
                return None
            for root, canonical in apple_roots:
                if actual.is_relative_to(root):
                    return os.fspath(canonical / actual.relative_to(root))
            return os.fspath(actual)
        except (OSError, ValueError):
            return None

    return resolve


class LibraryIdentity(NamedTuple):
    path: str
    size: int
    mtime: str

    @classmethod
    def from_stamp(cls, path: Path, stamp: tuple[int, ...]) -> "LibraryIdentity | None":
        # Match stat().st_mtime as serialized by FileRecord, without
        # first rounding the full nanosecond value to a float.
        seconds, nanos = divmod(stamp[3], 1_000_000_000)
        try:
            mtime = datetime.fromtimestamp(seconds + 1e-9 * nanos, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        return cls(os.path.normpath(path), stamp[2], mtime.isoformat())


def _identity(
    record: Mapping[str, object], resolve: PathResolver
) -> LibraryIdentity | None:
    path, size, mtime = (record.get(key) for key in ("path", "size_bytes", "mtime"))
    expected = record.get("canonical_path")
    if (
        isinstance(path, str)
        and isinstance(size, int)
        and isinstance(mtime, str)
        and record.get("exists") is True
        and (expected is None or isinstance(expected, str))
        and (canonical := resolve(path, expected)) is not None
    ):
        return LibraryIdentity(canonical, size, mtime)
    return None


class LibraryResult(NamedTuple):
    output: LibraryIdentity
    finished: str
    job_id: str
    sources: tuple[LibraryIdentity, ...]
    complete_sources: bool
    person_safe: bool


_GENOTYPE_KINDS = {"bam", "cram", "vcf", "bcf"}


def _single_sample(record: Mapping[str, object]) -> bool:
    kind = record.get("kind")
    if not isinstance(kind, str):
        return False
    if kind not in _GENOTYPE_KINDS:
        return True
    artifact = record.get("artifact")
    samples = artifact.get("samples") if isinstance(artifact, dict) else None
    return (
        isinstance(samples, list)
        and len(samples) == 1
        and isinstance(samples[0], str)
        and bool(samples[0].strip())
    )


def _selects_sample(params: Mapping[str, object]) -> bool:
    return any(
        params.get(name)
        for name in (
            "sample",
            "samples",
            "proband_sample",
            "mother_sample",
            "father_sample",
        )
    )


def library_results(job: Job, resolve: PathResolver) -> list[LibraryResult]:
    if job.status != "succeeded" or not job.result:
        return []
    inputs = job.result.get("inputs")
    outputs = job.result.get("outputs")
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        return []
    person_inputs = not _selects_sample(job.params) and all(
        isinstance(record, dict) and _single_sample(record) for record in inputs
    )
    resolve = cache(resolve)
    # Artifact sources name individual inputs or sibling outputs. Join those
    # edges back to the file records for their recorded size and timestamp.
    by_edge: dict[tuple[str, str], LibraryIdentity] = {}
    default_sources: set[LibraryIdentity] = set()
    reads: set[LibraryIdentity] = set()
    results: list[LibraryResult] = []
    for record in [*inputs, *outputs]:
        if (
            isinstance(record, dict)
            and (identity := _identity(record, resolve)) is not None
            and isinstance(digest := record.get("fingerprint"), str)
        ):
            by_edge[identity.path, digest] = identity
    for record in inputs:
        if (
            isinstance(record, dict)
            and (identity := _identity(record, resolve)) is not None
        ):
            default_sources.add(identity)
            if record.get("kind") == "fastq":
                reads.add(identity)
    declared_reads = sum(
        isinstance(record, dict) and record.get("kind") == "fastq" for record in inputs
    )
    input_paths = {source.path for source in default_sources}
    for record in outputs:
        if (
            not isinstance(record, dict)
            or (output := _identity(record, resolve)) is None
            # An in-place operation isn't a producer.
            or output.path in input_paths
        ):
            continue
        artifact = record.get("artifact")
        if isinstance(artifact, dict):
            if artifact.get("retained") is False:
                continue
            edges = artifact.get("sources")
            retained = [
                edge
                for edge in (edges if isinstance(edges, list) else [])
                if isinstance(edge, dict) and edge.get("retained") is not False
            ]
            sources = {
                by_edge[key]
                for edge in retained
                if isinstance(path := edge.get("path"), str)
                and isinstance(digest := edge.get("fingerprint"), str)
                and (canonical := resolve(path, None)) is not None
                and (key := (canonical, digest)) in by_edge
            }
            # FASTQ inputs have file records, but aren't typed artifacts.
            if not edges:
                sources = reads
                complete = len(reads) == declared_reads
            else:
                complete = isinstance(edges, list) and len(sources) == len(retained)
        else:
            sources = default_sources
            complete = len(sources) == len(inputs)
        results.append(
            LibraryResult(
                output,
                job.finished or "",
                job.id,
                tuple(sorted(s for s in sources if s.path != output.path)),
                complete and all(source.path != output.path for source in sources),
                person_inputs and _single_sample(record),
            )
        )
    return results


def relate_library(
    files: dict[LibraryIdentity, LibraryFile], results: Iterable[LibraryResult]
) -> None:
    latest: dict[LibraryIdentity, LibraryResult] = {}
    for result in results:
        previous = latest.get(result.output)
        if result.output in files and (
            previous is None
            or (result.finished, result.job_id) > (previous.finished, previous.job_id)
        ):
            latest[result.output] = result
    for identity, result in latest.items():
        output = files[identity]
        output["job"] = result.job_id
        if not result.person_safe:
            output["person_sources_complete"] = False
        for source_identity in result.sources:
            source = files.get(source_identity)
            if source is not None:
                output.setdefault("source_ids", []).append(source["id"])
                source.setdefault("result_ids", []).append(output["id"])
        if (
            result.complete_sources
            and result.sources
            and all(source in files for source in result.sources)
        ):
            output["sources_complete"] = True
            if result.person_safe:
                output["person_sources_complete"] = True
    for file in files.values():
        if "source_ids" in file:
            file["source_ids"].sort()
        if "result_ids" in file:
            file["result_ids"].sort()
