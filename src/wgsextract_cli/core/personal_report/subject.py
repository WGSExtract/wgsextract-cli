"""Verify the person attached to evidence without running external tools."""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import file_facts
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import is_vcf_path
from wgsextract_cli.core.vcf_samples import vcf_sample_index

if TYPE_CHECKING:
    from .context import Source

ALIGNMENTS = (".bam", ".cram")


def vcf_names(path: Path) -> list[str]:
    if not is_vcf_path(path) or not read_scope.may_follow(path):
        return []
    kind = "bcf" if path.suffix.casefold() == ".bcf" else "vcf"
    return file_facts(str(path), kind).samples


def report_vcf_sample(path: Path | None, requested: str | None) -> str | None:
    """Resolve the report subject from its own callset, when readable."""
    names = vcf_names(path) if path is not None else []
    return names[vcf_sample_index(names, requested, path=path)] if names else requested


def alignment_names(path: Path, sources: Sequence["Source"]) -> list[str]:
    """Use a readable BAM header or a fingerprinted artifact's recorded SMs."""
    if not read_scope.may_follow(path):
        return []
    names = file_facts(str(path), path.suffix.lower()[1:]).samples
    if names:
        return names

    recorded = [
        record
        for source in sources
        for kind in ("inputs", "outputs")
        for record in source.records(kind)
        if record.get("fingerprint")
        and isinstance(record.get("artifact"), Mapping)
        and record["artifact"].get("samples")
        and source.locate(str(record.get("path"))) == path
    ]
    if not recorded:
        return []
    fingerprint = file_fingerprint(path)
    identities = [
        record["artifact"]["samples"]
        for record in recorded
        if record["fingerprint"] == fingerprint
    ]
    return sorted(
        {name for names in identities for name in names if isinstance(name, str)}
    )


def alignment_matches(path: Path, sample: str, sources: Sequence["Source"]) -> bool:
    return alignment_names(path, sources) == [sample]


def source_alignments(source: "Source") -> set[Path]:
    return {
        source.locate(path)
        for item in source.records("inputs")
        if isinstance(path := item.get("path"), str)
        and Path(path).suffix.lower() in ALIGNMENTS
        and item.get("role")
        not in {"father", "mother", "reference", "alignment_reference"}
    }


def source_revision_matches(source: "Source", path: Path) -> bool:
    """A current header cannot identify a run made from superseded bytes."""
    for row in source.records("inputs"):
        if (
            (digest := row.get("fingerprint"))
            and isinstance(value := row.get("path"), str)
            and source.locate(value) == path
            and (not read_scope.may_follow(path) or file_fingerprint(path) != digest)
        ):
            return False
    return True


def source_reads_match(
    source: "Source", sample: str | None, sources: Sequence["Source"]
) -> bool:
    return sample is None or all(
        alignment_matches(path, sample, sources)
        and source_revision_matches(source, path)
        for path in source_alignments(source)
    )


def source_vcf_matches(
    source: "Source", sample: str | None, bound: str | None, shared: bool
) -> bool:
    """Only attach findings from the report's selected person."""
    verified = False
    for path in source.sample_files():
        names = vcf_names(path)
        if (
            names
            and sample is not None
            and (
                sample not in names
                or (bound != sample and not source_revision_matches(source, path))
            )
        ):
            return False
        if len(names) <= 1:
            verified |= bool(names)
            continue
        try:
            index = vcf_sample_index(names, sample, path=path)
        except UsageError:
            return False
        if bound != names[index]:
            return False
        verified = True
    if source.metrics.get("vcf_multisample"):
        return sample is not None and bound == sample
    if shared and not (verified or source_alignments(source) or bound == sample):
        return False
    return sample is None or bound is None or bound == sample


def outside_calls_match(
    source: "Source",
    sources: Sequence["Source"],
    matched: Callable[["Source"], bool],
    *,
    require_producer: bool,
) -> bool:
    for item in source.records("inputs"):
        if item.get("role") != "pharmcat_outside_call" or not isinstance(
            path := item.get("path"), str
        ):
            continue
        path_on_disk = source.locate(path)
        fingerprint = item.get("fingerprint")
        candidates = [
            (run, row)
            for run in sources
            for row in run.records("outputs")
            if isinstance(output := row.get("path"), str)
            and run.locate(output) == path_on_disk
        ]
        producers = [
            run
            for run, row in candidates
            if not fingerprint or row.get("fingerprint") == fingerprint
        ]
        if candidates and not producers:
            return False
        if (
            require_producer
            and (
                not fingerprint or not any(source_alignments(run) for run in producers)
            )
        ) or any(not matched(run) for run in producers):
            return False
    return True
