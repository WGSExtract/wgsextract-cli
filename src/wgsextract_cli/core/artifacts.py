"""Run lineage and typed BAM/VCF artifacts in result manifests (pilot, #1182).

Every result document carries a ``run`` record: this run's ``id``, the
``root`` run of the workflow it belongs to, the ``parent`` that started it
and its ``step`` there, and, for a workflow, the ``children`` its steps ran or
reused, with the step journal's reason. A BAM, CRAM, VCF or BCF a run read or
wrote gets an ``artifact`` record: what the file is scientifically (assembly,
samples, index readiness), what it is to the workflow (final, intermediate,
cache or temp, kept or discarded) and where it came from (the producing run
and its source files). docs/result-manifest.md describes the fields.

Facts come from the file itself (``artifact_facts``: its header and its
index, read without running a tool) and its fingerprint. A producer comes from the
manifest beside the file, and only when that manifest lists the file with the
same fingerprint; otherwise the file is ``external`` and nothing about its
history is assumed.

``artifact_checks.require_consumable`` is the consumer side: it refuses an input whose
assembly, reference, sample or index doesn't fit before the scientific tool
starts, with a stable ``code`` on the error.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from wgsextract_cli.core.artifact_facts import (
    file_facts,
    index_state,
    read_header,
)
from wgsextract_cli.core.artifact_records import (
    _LIFECYCLES as _LIFECYCLES,
)
from wgsextract_cli.core.artifact_records import (
    GENOMIC_KINDS as GENOMIC_KINDS,
)
from wgsextract_cli.core.artifact_records import (
    ArtifactFingerprint as ArtifactFingerprint,
)
from wgsextract_cli.core.artifact_records import (
    ArtifactIndex as ArtifactIndex,
)
from wgsextract_cli.core.artifact_records import (
    ArtifactRecord as ArtifactRecord,
)
from wgsextract_cli.core.artifact_records import (
    ChildRun as ChildRun,
)
from wgsextract_cli.core.artifact_records import (
    Lifecycle as Lifecycle,
)
from wgsextract_cli.core.artifact_records import (
    Origin as Origin,
)
from wgsextract_cli.core.artifact_records import (
    Producer as Producer,
)
from wgsextract_cli.core.artifact_records import (
    RunId as RunId,
)
from wgsextract_cli.core.artifact_records import (
    RunRecord as RunRecord,
)
from wgsextract_cli.core.artifact_records import (
    SourceEdge as SourceEdge,
)
from wgsextract_cli.core.artifact_records import (
    _edges as _edges,
)
from wgsextract_cli.core.artifact_records import (
    artifact_from_dict as artifact_from_dict,
)
from wgsextract_cli.core.artifact_records import (
    ended_as as ended_as,
)
from wgsextract_cli.core.artifact_records import (
    finished_step as finished_step,
)
from wgsextract_cli.core.artifact_records import (
    lineage_args as lineage_args,
)
from wgsextract_cli.core.artifact_records import (
    new_run_id as new_run_id,
)
from wgsextract_cli.core.artifact_records import (
    producer_from_dict as producer_from_dict,
)
from wgsextract_cli.core.artifact_records import (
    started_step as started_step,
)

if TYPE_CHECKING:
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import CommandResult

_FULL_DIGEST_LIMIT = 3 << 20  # results.fingerprint hashes whole files this small


def _digest_kind(record: FileRecord) -> Literal["full", "sampled"] | None:
    if record.fingerprint is None or record.size_bytes is None:
        return None
    return "full" if record.size_bytes <= _FULL_DIGEST_LIMIT else "sampled"


# --- recorded producers ---------------------------------------------------


@dataclass
class _Recorded:
    producer: Producer
    lifecycle: Lifecycle | None
    reference: str | None
    called_from: list[SourceEdge]  # see ArtifactRecord.called_from


_MANIFEST_SCAN_LIMIT = 256


def recorded_producer(record: FileRecord) -> _Recorded | None:
    """The producer a manifest for ``record`` names for this exact file
    (same path and fingerprint): its own ``manifests/<file>.manifest.json``
    first, then any other in ``manifests/`` (or a legacy manifest beside the
    file), since a command writes one manifest for all its outputs (``vcf
    call``'s indels in ``snps.vcf.manifest.json``) and a workflow names its
    own (``analyze.manifest.json``)."""
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.result_files import MANIFEST_SUFFIX, manifest_path_for

    if record.fingerprint is None:
        return None
    own = manifest_path_for(record.path)
    legacy_own = Path(record.path).parent / own.name
    # Both exact names first, so a crowded folder can't push them out.
    candidates: list[Path] = [own, legacy_own]
    others: list[Path] = []
    for folder in (own.parent, legacy_own.parent):
        try:
            others.extend(
                sorted(
                    p
                    for p in folder.glob(f"*{MANIFEST_SUFFIX}")
                    if p not in candidates
                    and not p.name.endswith(f".failed{MANIFEST_SUFFIX}")
                )
            )
        except OSError:
            pass
    candidates.extend(others[:_MANIFEST_SCAN_LIMIT])

    for manifest in candidates:
        # A server job reads only the folders it allows, manifests included;
        # a FIFO or device named like a manifest would block the read.
        if not read_scope.may_follow(manifest) or not manifest.is_file():
            continue
        if found_rec := _producer_in(manifest, record):
            return found_rec
    return None


def _producer_in(manifest: Path, record: FileRecord) -> _Recorded | None:
    from wgsextract_cli.core.result_files import SCHEMA_ID

    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("schema") != SCHEMA_ID:
        return None
    run = document.get("run")
    run = run if isinstance(run, dict) else {}
    outputs = document.get("outputs")
    for output in outputs if isinstance(outputs, list) else []:
        if (
            not isinstance(output, dict)
            or output.get("path") != record.path
            or output.get("fingerprint") != record.fingerprint
        ):
            continue
        artifact = output.get("artifact")
        if artifact is None:  # written before artifacts: by the document's run
            artifact = {
                "producer": {
                    "run": run.get("id"),
                    "root": run.get("root"),
                    "command": document.get("command"),
                    "step": run.get("step"),
                }
            }
        # An artifact without a producer is one nobody knows the history of.
        producer = producer_from_dict(
            artifact.get("producer") if isinstance(artifact, dict) else None
        )
        if producer is None:
            continue
        assert isinstance(artifact, dict)
        lifecycle = artifact.get("lifecycle")
        reference = artifact.get("reference")
        return _Recorded(
            producer,
            lifecycle if lifecycle in _LIFECYCLES else None,
            reference if isinstance(reference, str) else None,
            _edges(artifact.get("called_from")),
        )
    return None


# --- annotating a result ---------------------------------------------------


def _annotatable(record: FileRecord) -> bool:
    # A regular file: a FIFO or device (``/dev/stdin``) is never opened.
    return record.kind in GENOMIC_KINDS and record.size_bytes is not None


def input_artifact(record: FileRecord) -> ArtifactRecord:
    facts = file_facts(record.path, record.kind)
    recorded = recorded_producer(record)
    return ArtifactRecord(
        origin="recorded" if recorded else "external",
        lifecycle=recorded.lifecycle if recorded else None,
        digest_kind=_digest_kind(record),
        assembly=facts.assembly,
        reference=recorded.reference if recorded else None,
        samples=facts.samples,
        index=facts.index,
        producer=recorded.producer if recorded else None,
        called_from=recorded.called_from if recorded else [],
    )


def unrecorded_output(path: str | os.PathLike[str], role: str) -> ArtifactRecord | None:
    """A reused output whose step journal doesn't name the run that wrote it
    (a journal from before run lineage): described as an input is, from a
    manifest beside it naming this exact file, else with its history unknown;
    never credited to the run reusing it. None for a non-genomic file."""
    from wgsextract_cli.core.result_files import FileRecord, file_kind

    if file_kind(str(path)) not in GENOMIC_KINDS:
        return None
    record = FileRecord.describe(path, role)
    return input_artifact(record) if _annotatable(record) else None


def edge(record: FileRecord, *, retained: bool = True) -> SourceEdge:
    artifact = record.artifact
    return SourceEdge(
        path=record.path,
        role=record.role,
        fingerprint=record.fingerprint,
        producer=artifact.producer.run if artifact and artifact.producer else None,
        lifecycle=artifact.lifecycle if artifact else None,
        retained=retained and (artifact.retained if artifact else True),
    )


def _called_from(
    record: FileRecord,
    samples: Sequence[str],
    sources: Sequence[SourceEdge],
    by_path: Mapping[str, FileRecord],
) -> list[SourceEdge]:
    """The reads a VCF/BCF output's calls come from, when its sample columns
    are theirs: the reads its VCF sources were called from when it keeps
    their samples (a filtered or annotated copy), and its BAM/CRAM sources
    when it names only their @RG SM (for a CRAM, whose header isn't read,
    when no other VCF went into it). None when a VCF source
    without that ancestry names its samples too: an external VCF phased
    with the reads (``call phase``) or annotated from recorded calls."""
    if record.kind not in ("vcf", "bcf") or not samples:
        return []
    named = set(samples)
    reads: list[tuple[SourceEdge, ArtifactRecord]] = []
    others: list[ArtifactRecord] = []  # VCFs that may have named its samples
    unknown = False  # reads whose SM isn't known
    for source in sources:
        origin = by_path.get(source.path)
        artifact = origin.artifact if origin else None
        if origin is None or artifact is None:
            continue
        if origin.kind in ("bam", "cram"):
            reads.append((source, artifact))
            unknown |= origin.kind == "cram" and not artifact.samples
        # Calls this run deleted (call all --merge's parts) name nothing.
        elif artifact.retained:
            others.append(artifact)
    # Any VCF naming its samples may have supplied them, so each must vouch
    # (an external VCF annotated from recorded calls naming the same sample
    # keeps its own genotypes).
    naming = [a for a in others if named <= set(a.samples)]
    if any(not a.called_from for a in naming):
        return []
    found = {(e.path, e.fingerprint): e for a in naming for e in a.called_from}
    sms = {sm for _, artifact in reads for sm in artifact.samples}
    if named <= sms or (unknown and not others):
        for source, _ in reads:
            found.setdefault((source.path, source.fingerprint), source)
    return list(found.values())


def annotate(
    result: CommandResult,
    *,
    lifecycles: Mapping[str, Lifecycle],
    sources: Mapping[str, Sequence[str]],
    carried: Mapping[str, ArtifactRecord],
    discarded: Sequence[FileRecord],
    producers: Mapping[str, Producer],
    omit_sample_names: set[str],
) -> None:
    """Fill in the artifact records of ``result``'s BAM/CRAM/VCF/BCF files.

    ``lifecycles`` and ``sources`` are what the command declared per output
    path (default: final, made from every genomic input); ``carried`` are a
    step's own records, kept as that step wrote them; ``discarded`` are files
    the run made and deleted, which stay attributable as sources;
    ``producers`` name the earlier run that wrote a file a reused step
    reports. A file an earlier workflow wrote is ``recorded``."""
    for record in result.inputs:
        if _annotatable(record):
            record.artifact = input_artifact(record)
    by_path = {r.path: r for r in [*result.inputs, *discarded] if r.artifact}
    default = [edge(r) for r in result.inputs if r.artifact]
    reference = result.provenance.reference
    producer = Producer(
        run=result.run.id,
        root=result.run.root,
        command=result.command,
        step=result.run.step,
    )
    # A step's own records first, so the run's other outputs can name them.
    for record in sorted(result.outputs, key=lambda r: r.path not in carried):
        if not _annotatable(record):
            continue
        private_samples = record.path in omit_sample_names
        if record.path in carried:
            # As the step described it, with its index as it is now.
            record.artifact = carried[record.path]
            if private_samples:
                record.artifact = replace(record.artifact, samples=[], called_from=[])
            record.artifact.index = index_state(
                record.path, record.kind, read_header(record.path, record.kind)
            )
            made = record.artifact.producer
            if made and made.root != result.run.root:
                record.artifact.origin = "recorded"
            by_path.setdefault(record.path, record)
            continue
        facts = file_facts(record.path, record.kind)
        samples = [] if private_samples else facts.samples
        declared = sources.get(record.path)
        made = producers.get(record.path, producer)
        edges = (
            default
            if declared is None
            else [edge(by_path[p]) for p in declared if p in by_path]
        )
        record.artifact = ArtifactRecord(
            origin="this_run" if made.root == result.run.root else "recorded",
            lifecycle=lifecycles.get(record.path, "final"),
            digest_kind=_digest_kind(record),
            assembly=facts.assembly,
            reference=reference.fingerprint if reference else None,
            samples=samples,
            index=facts.index,
            producer=made,
            sources=edges,
            called_from=_called_from(record, samples, edges, by_path),
        )


class Lineage:
    """What a command declared about its outputs' lineage, until the
    result is finalised and ``annotate`` describes its artifacts."""

    def __init__(self) -> None:
        self.lifecycles: dict[str, Lifecycle] = {}
        self.sources: dict[str, list[str]] = {}
        self.carried: dict[str, ArtifactRecord] = {}
        self.producers: dict[str, Producer] = {}
        self.discarded: list[FileRecord] = []
        self.omit_sample_names: set[str] = set()

    def declare(
        self,
        path: str,
        lifecycle: Lifecycle | None,
        sources: Sequence[str | os.PathLike[str]] | None,
        artifact: ArtifactRecord | None,
        producer: Producer | None = None,
    ) -> None:
        if lifecycle is not None:
            self.lifecycles[path] = lifecycle
        if sources is not None:
            self.sources[path] = [str(Path(s).expanduser().absolute()) for s in sources]
        if artifact is not None:
            self.carried[path] = artifact
        if producer is not None:
            self.producers[path] = producer

    def discard(
        self, records: Sequence[FileRecord], run: RunRecord, command: str
    ) -> None:
        """Keep ``records``, whose files are about to be deleted, as this
        run's temporary files."""
        for record in records:
            record.refresh()
            record.artifact = ArtifactRecord(
                origin="this_run",
                lifecycle="temp",
                retained=False,
                digest_kind=_digest_kind(record),
                producer=Producer(run.id, run.root, command, run.step),
            )
            self.discarded.append(record)

    def annotate(self, result: CommandResult) -> None:
        try:
            annotate(
                result,
                lifecycles=self.lifecycles,
                sources=self.sources,
                carried=self.carried,
                discarded=self.discarded,
                producers=self.producers,
                omit_sample_names=self.omit_sample_names,
            )
        except Exception:  # lineage must never fail a run
            logging.warning("Could not describe the run's artifacts.", exc_info=True)
