"""Indexed local alignment checks and sparse read collection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.alignment.metadata import (
    get_bam_header,
    read_group_samples,
    read_groups,
)
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command


@dataclass(frozen=True)
class AlignmentReads:
    path: str
    index: str
    reference: str
    lengths: dict[str, int]
    read_groups: tuple[str, ...]
    sample: str | None = None
    build: str | None = None

    @classmethod
    def checked(
        cls, alignment: Path, fasta: Path | None, sample: str | None = None
    ) -> AlignmentReads:
        path = str(absolute_path(alignment))
        if not Path(path).is_file() or not path.lower().endswith((".bam", ".cram")):
            raise UsageError("--alignment requires a local BAM or CRAM.")
        index = alignment_index(path)
        if index is None:
            raise UsageError("Alignment index missing; run samtools index first.")
        header = get_bam_header(path)
        lengths = sequence_lengths(header)
        reference = (
            str(absolute_path(fasta))
            if fasta
            else library_alignment_fasta(ReferenceLibrary(None), path, lengths)
        )
        if not Path(reference).is_file() or not Path(reference + ".fai").is_file():
            raise UsageError("An indexed local alignment FASTA is required.")
        build = validate_calling_reference(path, reference)
        samples = set(read_group_samples(header))
        if len(samples) != 1 or (sample is not None and samples != {sample}):
            raise UsageError(
                "Alignment must have one sample in SM tags matching --sample/the VCF."
            )
        sample = next(iter(samples))
        groups = tuple(
            g["ID"]
            for g in read_groups(header)
            if g.get("SM") == sample and g.get("ID")
        )
        if not groups:
            raise UsageError("The alignment sample has no named read groups.")
        return cls(path, index, reference, lengths, groups, sample, build)

    def read_subset(self, regions: Path, work: Path) -> str:
        groups = []
        if self.read_groups:
            group_file = work / "alignment_read_groups.txt"
            group_file.write_text(
                "\n".join(self.read_groups) + "\n", encoding="utf-8", newline="\n"
            )
            groups = ["-D", f"RG:{group_file}"]
        reads = str(work / "alignment_reads.bam")
        run_command(
            ["samtools", "view", "-b", "-M", "-L", str(regions), "-T", self.reference,
             "-e", "mapq < 255 && max(qual) < 255", *groups,
             "-o", reads, "-X", self.path, self.index]
        )  # fmt: skip
        return reads


def library_alignment_fasta(
    library: ReferenceLibrary, alignment: str, lengths: dict[str, int]
) -> str:
    if not lengths:
        raise WGSExtractError(
            f"Cannot read @SQ contig names and lengths from {alignment}."
        )
    matches = library.matching_alignment_fastas(lengths)
    if len(matches) == 1:
        return matches[0]
    problem = (
        f"Multiple indexed FASTAs match: {', '.join(matches)}."
        if matches
        else f"No indexed FASTA matches its @SQ contigs in {library.root or 'the reference library'}."
    )
    raise WGSExtractError(
        f"Cannot select an alignment FASTA for {alignment}. {problem} "
        "Pass the original indexed FASTA with --alignment-reference."
    )
