"""Verify the person attached to evidence without running external tools."""

import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import alignment_samples, read_header
from wgsextract_cli.core.raw._io import peek_dfna_header
from wgsextract_cli.core.raw.reader import is_dfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import is_vcf_path
from wgsextract_cli.core.vcf_samples import header_samples, vcf_sample_index

if TYPE_CHECKING:
    from .context import Source

ALIGNMENTS = (".bam", ".cram")


def vcf_names(path: Path) -> list[str]:
    if not is_vcf_path(path) or not read_scope.may_follow(path) or not path.is_file():
        return []
    kind = "bcf" if path.suffix.casefold() == ".bcf" else "vcf"
    header = read_header(path, kind)
    return header_samples(header) if header else []


def dfasta_names(path: Path) -> list[str]:
    if (
        not is_dfasta_path(path)
        or not read_scope.may_follow(path)
        or not path.is_file()
    ):
        return []
    header = peek_dfna_header(path)
    if header is not None:
        name = header.modifiers.get("name", "").strip()
        if name:
            return [name]
    return [input_stem(path)]


def report_vcf_sample(path: Path | None, requested: str | None) -> str | None:
    """Resolve the report subject from its own callset, when readable."""
    if path is not None and is_dfasta_path(path):
        names = dfasta_names(path)
        if requested is not None and names and requested not in names:
            raise UsageError(
                f"Sample {requested!r} is not in {path.name} (found {names[0]!r})."
            )
        return names[0] if names else requested
    names = vcf_names(path) if path is not None else []
    return names[vcf_sample_index(names, requested, path=path)] if names else requested


def alignment_names(
    path: Path, sources: Sequence["Source"], *, require_complete: bool = True
) -> list[str]:
    """Use a local alignment header or a fingerprinted artifact's recorded SMs."""
    if not read_scope.may_follow(path):
        return []
    names = alignment_samples(path, require_complete=require_complete)
    if names is not None:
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


def infer_alignment_sample(
    path: Path | None, sources: Sequence["Source"], tracked_files: Iterable[Path]
) -> str | None:
    """Resolve an alignment-only report without silently choosing one person."""
    primary = alignment_names(path, sources, require_complete=False) if path else []
    other_paths = {file for file in tracked_files if file.suffix.lower() in ALIGNMENTS}
    for source in sources:
        other_paths.update(source_alignments(source))
    samples = set(primary) | {
        name
        for file in other_paths - {path}
        for name in alignment_names(file, sources, require_complete=False)
    }
    if len(samples) > 1:
        raise UsageError(
            "The folder has alignments for several samples; choose one with --input."
        )
    if samples and path is not None and not primary:
        raise UsageError(
            "The primary alignment does not identify a sample; "
            "choose an alignment with --input."
        )
    return next(iter(samples), None)


def workspace_matches(
    folder: Path,
    main_file: Path | None,
    sample: str,
    sources: Sequence["Source"],
    tracked_files: Iterable[Path],
) -> bool:
    """Trust a folder declaration only when its genomic files identify one person."""

    def matches(path: Path) -> bool:
        if not read_scope.may_follow(path) or not path.is_file():
            return False
        return (
            alignment_matches(path, sample, sources)
            if path.suffix.lower() in ALIGNMENTS
            else dfasta_names(path) == [sample]
            if is_dfasta_path(path)
            else vcf_names(path) == [sample]
        )

    def raise_walk_error(error: OSError) -> None:
        raise error

    if not read_scope.may_follow(folder):
        return False
    paths = set(tracked_files)
    if main_file is not None:
        paths.add(main_file)
    for source in sources:
        paths.update(source.sample_files())
        paths.update(source_alignments(source))
    try:
        for directory, subdirs, files in os.walk(folder, onerror=raise_walk_error):
            root = Path(directory)
            if any(
                not read_scope.may_follow(subdir) or subdir.is_symlink()
                for subdir in (root / name for name in subdirs)
            ):
                return False
            paths.update(
                path
                for name in files
                if (path := root / name).suffix.lower() in ALIGNMENTS
                or is_vcf_path(path)
                or is_dfasta_path(path)
            )
        genomic = {
            path
            for path in paths
            if path.suffix.lower() in ALIGNMENTS
            or is_vcf_path(path)
            or is_dfasta_path(path)
        }
        return bool(genomic) and all(matches(path) for path in genomic)
    except OSError:
        return False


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
        names = dfasta_names(path) if is_dfasta_path(path) else vcf_names(path)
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
