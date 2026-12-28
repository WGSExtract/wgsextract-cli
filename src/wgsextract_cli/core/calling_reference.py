"""Fail before decoding reads with a reference from another assembly."""

from collections.abc import Sequence
from pathlib import Path

from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.builds import build_from_path, canonical_build
from wgsextract_cli.core.ref_library.assets import (
    fasta_index_build,
    header_sequences,
    read_fai_lengths,
    sequence_dictionary,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.models import identify_reference, sequence_lengths
from wgsextract_cli.core.utils import WGSExtractError


def validate_calling_reference(
    alignment: str,
    fasta: str,
    *,
    allow_reference_subset: bool = False,
    check_assembly: bool = False,
    assembly: str | None = None,
) -> str | None:
    """Require every input SQ to exist with the same name and length.

    An alignment may contain a subset of the reference dictionary. Sequence
    content is checked only where both dictionaries provide an M5 checksum.
    With check_assembly, also compare their known builds and any explicit
    assembly, even if the alignment only covers part of the reference.
    Return the FASTA's build when confirmed by its sequence metadata.
    """
    header = get_bam_header(alignment)
    sequences = header_sequences(header)
    if not sequences:
        raise WGSExtractError(
            f"Cannot validate {alignment}: alignment header has no @SQ."
        )
    if not Path(fasta + ".fai").is_file() and not (
        fasta.lower().endswith(".gz") and not is_bgzf(fasta)
    ):
        from .fasta_index import build_fasta_indexes

        build_fasta_indexes(fasta)
    lengths = read_fai_lengths(fasta)
    reference_sequences = None
    if not lengths and fasta.lower().endswith(".gz"):
        # Ordinary gzip cannot be faidx'd. Callers with plain_reference()
        # still support it; samtools dict can inspect it without decoding reads.
        reference_sequences = sequence_dictionary(fasta)
        lengths = {row["SN"]: int(row["LN"]) for row in reference_sequences or ()}
    if not lengths:
        raise WGSExtractError(
            f"Cannot validate reference {fasta} for {alignment}: "
            "no FASTA .fai/.dict sequence metadata available."
        )
    reference_build = fasta_index_build(fasta, lengths=lengths)
    if check_assembly:
        _validate_assembly(alignment, header, fasta, reference_build, assembly)
    if allow_reference_subset and not any(row["SN"] in lengths for row in sequences):
        raise WGSExtractError(
            f"Incompatible calling reference {fasta}: no input contigs match."
        )
    # Do not scan an entire human FASTA just to compute checksums. Existing
    # dictionaries let us catch same-length replacements without that cost.
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    dictionary = Path(reference_dict_path(fasta))
    if dictionary.is_file():
        reference_sequences = header_sequences(dictionary.read_text(encoding="utf-8"))
    problems = alignment_reference_problems(
        sequences,
        lengths,
        reference_sequences or (),
        allow_reference_subset=allow_reference_subset,
    )
    if problems:
        from wgsextract_cli.core.artifact_checks import ArtifactIncompatible
        from wgsextract_cli.core.artifact_facts import assembly_of
        from wgsextract_cli.core.errors import ArtifactProblem

        reads = assembly_of({row["SN"]: int(row["LN"]) for row in sequences})
        built = assembly_of(lengths)
        build_mismatch = reads and built and reads != built
        raise ArtifactIncompatible(
            "assembly_mismatch" if build_mismatch else "reference_mismatch",
            f"Incompatible calling reference {fasta} for {alignment}: "
            + (
                f"the reads are on {reads}, the reference is {built}; "
                if build_mismatch
                else ""
            )
            + "; ".join(problems[:5])
            + ". Use the FASTA used to align this input (same build and contig names).",
            artifact=ArtifactProblem(alignment),
        )
    return reference_build


def alignment_reference_problems(
    sequences: list[dict[str, str]],
    lengths: dict[str, int],
    reference_sequences: Sequence[dict[str, str]],
    *,
    allow_reference_subset: bool = False,
) -> list[str]:
    """Compare already-read dictionaries, without opening the reference."""
    problems = []
    reference = {row["SN"]: row for row in reference_sequences if "SN" in row}
    for sequence in sequences:
        name, length = sequence["SN"], int(sequence["LN"])
        if name not in lengths:
            if not allow_reference_subset:
                problems.append(f"{name}: missing from reference")
        elif lengths[name] != length:
            problems.append(f"{name}: input length {length}, reference {lengths[name]}")
        expected = reference.get(name, {}).get("M5")
        actual = sequence.get("M5")
        if expected and actual and expected.lower() != actual.lower():
            problems.append(f"{name}: sequence MD5 differs")
    return problems


def _validate_assembly(
    alignment: str,
    header: str,
    fasta: str,
    reference: str | None,
    assembly: str | None,
) -> None:
    """Compare each known build independently; neither names nor counts qualify."""
    model = identify_reference(header, sequence_signature(sequence_lengths(header)))
    aligned = (
        canonical_build(model.name)
        if model and model.evidence in {"signature", "chr1 length", "chrY length"}
        else None
    )
    requested = build_from_path(assembly) if assembly else None
    if len({aligned, reference, requested} - {None}) <= 1:
        return
    sources = []
    if aligned:
        sources.append(f"alignment header is {aligned}")
    if reference:
        sources.append(f"--ref is {reference}")
    if assembly:
        sources.append(f"--assembly is {assembly}")
    raise WGSExtractError(
        f"Incompatible calling reference {fasta} for {alignment}: "
        + ", ".join(sources)
        + ". Use the FASTA used to align this input and a matching assembly."
    )
