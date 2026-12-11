"""Project successful job manifests onto the current, visible Library files."""

import os
import stat
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    alignment_samples_complete,
    header_samples,
    read_header,
)
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.result_files import fingerprint

from .job_record import Job
from .library import file_stamp
from .library_browse import canonical_library_scope
from .operations import PathGuard, operations
from .transport import LibraryFile

if sys.platform == "win32":
    from ._viewer_windows import open_windows_viewer, windows_change_time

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


def record_identity(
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


class AlignmentEvidence(NamedTuple):
    identity: LibraryIdentity
    digest: str
    kind: str


class LibraryResult(NamedTuple):
    output: LibraryIdentity
    finished: str
    job_id: str
    sources: tuple[LibraryIdentity, ...]
    complete_sources: bool
    person_safe: bool
    alignments: tuple[AlignmentEvidence, ...]
    exact_copy: bool = False

    def with_verified_person_sources(
        self,
        visible: Collection[LibraryIdentity],
        resolve: PathResolver,
        verification: "AlignmentVerificationCache",
    ) -> "LibraryResult":
        if self.person_safe and not all(
            evidence.identity in visible and verification.matches(evidence, resolve)
            for evidence in self.alignments
        ):
            return self._replace(person_safe=False)
        return self


_GENOTYPE_KINDS = {"bam", "cram", "vcf", "bcf"}
_SAVED_ALIGNMENT_HEADER_LIMIT = 2 << 20


def _verified_alignment_sample(
    path: Path, stamp: tuple[int, ...], digest: str, kind: str
) -> bool:
    if fingerprint(path) != digest or file_stamp(path.lstat()) != stamp:
        return False
    header = (
        read_cram_header(path, limit=_SAVED_ALIGNMENT_HEADER_LIMIT)
        if kind == "cram"
        else read_header(path, kind, limit=_SAVED_ALIGNMENT_HEADER_LIMIT)
    )
    return bool(
        header
        and alignment_samples_complete(header)
        and len(header_samples(header, kind)) == 1
        and file_stamp(path.lstat()) == stamp
    )


@contextmanager
def _alignment_cache_stamp(
    path: Path, stamp: tuple[int, ...]
) -> Iterator[tuple[int, ...] | None]:
    if sys.platform == "win32":
        # Windows pathname ctime is creation time. Hold a no-write handle while
        # using the native change time to distinguish same-size, same-mtime edits.
        with open_windows_viewer(path.parent, (path.name,)) as stream:
            if file_stamp(os.fstat(stream.fileno())) != stamp:
                yield None
            else:
                yield (*stamp, windows_change_time(stream))
    else:
        yield stamp


class AlignmentVerificationCache:
    """Keep verification for the current inventory, including large libraries."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._visible: set[LibraryIdentity] = set()
        self._entries: dict[AlignmentEvidence, tuple[tuple[int, ...], bool]] = {}

    def retain(self, visible: Collection[LibraryIdentity]) -> None:
        with self._lock:
            self._visible = set(visible)
            self._entries = {
                evidence: value
                for evidence, value in self._entries.items()
                if evidence.identity in self._visible
            }

    def matches(self, evidence: AlignmentEvidence, resolve: PathResolver) -> bool:
        identity, digest, kind = evidence
        if resolve(identity.path, None) != identity.path:
            return False
        path = Path(identity.path)
        try:
            info = path.lstat()
            if is_cloud_offline(info):
                return False
            stamp = file_stamp(info)
            if (
                not stat.S_ISREG(info.st_mode)
                or LibraryIdentity.from_stamp(path, stamp) != identity
            ):
                return False
            with _alignment_cache_stamp(path, stamp) as cache_stamp:
                if cache_stamp is None:
                    return False
                with self._lock:
                    cached = self._entries.get(evidence)
                if cached and cached[0] == cache_stamp:
                    return cached[1]
                verified = _verified_alignment_sample(path, stamp, digest, kind)
        except (OSError, ValueError):
            return False
        with self._lock:
            if identity in self._visible:
                self._entries[evidence] = (cache_stamp, verified)
        return verified

    def matches_single_sample(
        self, record: Mapping[str, object], resolve: PathResolver
    ) -> bool:
        evidence: list[AlignmentEvidence] = []
        return (
            _single_sample(record, resolve, evidence)
            and bool(evidence)
            and self.matches(evidence[0], resolve)
        )


def _single_sample(
    record: Mapping[str, object],
    resolve: PathResolver,
    alignments: list[AlignmentEvidence],
) -> bool:
    kind = record.get("kind")
    if not isinstance(kind, str):
        return False
    if kind not in _GENOTYPE_KINDS:
        return True
    artifact = record.get("artifact")
    samples = artifact.get("samples") if isinstance(artifact, dict) else None
    single = (
        isinstance(samples, list)
        and len(samples) == 1
        and isinstance(samples[0], str)
        and bool(samples[0].strip())
    )
    # Known names are useful to compatibility checks even when some read
    # groups are unnamed. Verify completeness separately for attribution.
    if (kind in {"bam", "cram"} and single) or (kind == "cram" and not samples):
        identity = record_identity(record, resolve)
        digest = record.get("fingerprint")
        if identity is None or not isinstance(digest, str) or not digest:
            return False
        alignments.append(AlignmentEvidence(identity, digest, kind))
        return True
    return single


def selects_sample(job: Job) -> bool:
    if job.params.get("sample"):
        op = operations().get(job.op)
        if op is None or not any(
            field.name == "sample" and field.spec.sample_role == "output_label"
            for field in op.fields()
        ):
            return True
    return any(
        job.params.get(name)
        for name in ("samples", "proband_sample", "mother_sample", "father_sample")
    )


def library_results(
    job: Job, resolve: PathResolver, resolve_output: PathResolver | None = None
) -> list[LibraryResult]:
    if job.status != "succeeded" or not job.result:
        return []
    inputs = job.result.get("inputs")
    outputs = job.result.get("outputs")
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        return []
    resolve = cache(resolve)
    output_path = cache(resolve_output) if resolve_output is not None else resolve
    input_alignments: list[AlignmentEvidence] = []
    person_inputs = not selects_sample(job) and all(
        isinstance(record, dict) and _single_sample(record, resolve, input_alignments)
        for record in inputs
    )
    # Artifact sources name individual inputs or sibling outputs. Join those
    # edges back to the file records for their recorded size and timestamp.
    by_edge: dict[tuple[str, str], LibraryIdentity] = {}
    default_sources: set[LibraryIdentity] = set()
    reads: set[LibraryIdentity] = set()
    results: list[LibraryResult] = []
    for records, path_resolver in ((inputs, resolve), (outputs, output_path)):
        for record in records:
            if (
                isinstance(record, dict)
                and (identity := record_identity(record, path_resolver)) is not None
                and isinstance(digest := record.get("fingerprint"), str)
            ):
                by_edge[identity.path, digest] = identity
    for record in inputs:
        if (
            isinstance(record, dict)
            and (identity := record_identity(record, resolve)) is not None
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
            or (output := record_identity(record, output_path)) is None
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
                and (canonical := resolve(path, None) or output_path(path, None))
                is not None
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
        alignments = input_alignments.copy()
        person_safe = person_inputs and _single_sample(record, output_path, alignments)
        results.append(
            LibraryResult(
                output,
                job.finished or "",
                job.id,
                tuple(sorted(s for s in sources if s.path != output.path)),
                complete and all(source.path != output.path for source in sources),
                person_safe,
                tuple(alignments) if person_safe else (),
                job.op == "vcf/compress"
                and job.params.get("new_copy") is True
                and isinstance(artifact, dict)
                and record.get("role") == "bgzf_vcf",
            )
        )
    return results


def relate_library(
    files: dict[LibraryIdentity, LibraryFile], results: Iterable[LibraryResult]
) -> set[tuple[str, str]]:
    exact_copies: set[tuple[str, str]] = set()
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
            if result.exact_copy and len(result.sources) == 1:
                exact_copies.add((files[result.sources[0]]["id"], output["id"]))
            if result.person_safe:
                output["person_sources_complete"] = True
    for file in files.values():
        if "source_ids" in file:
            file["source_ids"].sort()
        if "result_ids" in file:
            file["result_ids"].sort()
    return exact_copies
