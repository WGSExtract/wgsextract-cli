"""Parameter declarations for read-file handling commands under ``reads``."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core import messages
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_CLI_HELP
from wgsextract_cli.core.utils import UsageError

from ..._params import Params, param
from ..._shared import input_param, memory_param, outdir_param, ref_param, threads_param
from ..bam import _ConvertParams, _gene_param, _InputParams, _region_param

SHARED_CLI_HELP = messages.CLI_HELP


@dataclass(frozen=True, kw_only=True)
class ReadsSortParams(_ConvertParams):
    """Coordinate-sort and index the input as ``<input>_sorted.bam`` (or
    ``.cram``), optionally limited to a region or gene. A whole-file sort first
    checks that the temporary and final files fit on disk."""

    COMMAND = "reads sort"

    memory: str | None = memory_param()
    region: str | None = _region_param()
    gene: str | None = _gene_param()


@dataclass(frozen=True, kw_only=True)
class ReadsIndexParams(_InputParams):
    """Index the input in place (``.bai`` or ``.crai``)."""

    COMMAND = "reads index"


@dataclass(frozen=True, kw_only=True)
class ReadsUnindexParams(_InputParams):
    """Delete the input's index files (``.bai``, ``.crai``, ``.csi``)."""

    COMMAND = "reads unindex"
    DELETES = True


@dataclass(frozen=True, kw_only=True)
class ReadsUnsortParams(_InputParams):
    """A name-sorted copy as ``<input>_unsorted.bam`` (or ``.cram``): Picard
    and GATK's queryname order (``SO:queryname``), so mates sit side by side
    as in an interleaved FASTQ. An unaligned BAM is refused: its reads are in
    this order already."""

    COMMAND = "reads unsort"

    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()


@dataclass(frozen=True, kw_only=True)
class ReadsMergeParams(Params):
    """Merge coordinate-sorted BAM/CRAM files of one sample aligned to the
    same reference (lanes, or several flow-cell runs) into one indexed file.

    Each run keeps its own read group, all with one sample name (SM) and
    platform (PL): an input without ``@RG`` lines gets one named after its
    file. Identical ``@RG`` lines in several inputs are one read group;
    conflicting ones get distinct IDs, with a warning. Inputs naming different
    samples or platforms, or repeating each other's reads, are refused.
    Methylation (MM/ML) and other tags are kept. Reports each input's and the
    merged file's autosomal depth."""

    COMMAND = "reads merge"

    inputs: tuple[Path, ...] = param(
        help="Coordinate-sorted BAM/CRAM files aligned to the same reference.",
        metavar="FILE",
        path="file",
        positional=True,
        required_message="reads merge needs at least two input files.",
        doc="Two or more coordinate-sorted BAM/CRAM files aligned to the same "
        "reference.",
    )
    output: str | None = param(
        None,
        help="Output file name or path (a bare name goes in --outdir; "
        "default: merged.bam, or merged.cram with --cram).",
        doc="Output file name or path; a bare name goes in outdir (default: "
        "merged.bam, or merged.cram with cram).",
        may_name_file=True,
    )
    cram: bool = param(False, help="Write CRAM instead of BAM.", action="store_true")
    attach_rg: bool = param(
        False,
        help="Name every input's read group after its file, even when all "
        "have @RG lines (inputs without them always get one).",
        action="store_true",
    )
    sample: str | None = param(
        None,
        help="Sample name (SM) for every read group; needed when the inputs "
        "name different samples, e.g. one person's runs labelled differently "
        "(default: the inputs' sample name, else the output file name).",
        sample_role="output_label",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("the first input's folder")
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_read_group_value("--sample", self.sample)
        if self.sample is not None and not self.sample.strip():
            raise UsageError("--sample must not be blank.")
        if self.attach_rg:
            for path in self.inputs:
                validate_read_group_value("Input file name", path.name)


@dataclass(frozen=True, kw_only=True)
class ReadsSplitParams(Params):
    """Split one FASTQ by each read's own name: an interleaved file into R1
    and R2 (by the read's mate, else by alternation), and reads by lane or by
    sequencing run (flowcell). Splitting by run disentangles files a vendor
    merged from different runs, such as a WGS and an exome run, or even two
    samples. Writes BGZF FASTQs named ``<sample>[_<flowcell>][_L<lane>]
    [_R1|_R2].fastq.gz`` and reports each one's reads; the input is never
    changed. Nothing to split (one run, one lane, not interleaved) is an
    error."""

    COMMAND = "reads split"

    input: Path = input_param("The FASTQ file to split.")
    split_pairs: bool = param(
        False,
        help="Split interleaved pairs into R1 and R2 files.",
        action="store_true",
    )
    split_lanes: bool = param(
        False, help="Write each lane's reads to their own files.", action="store_true"
    )
    split_runs: bool = param(
        False,
        help="Write each sequencing run's (flowcell's) reads to their own files.",
        action="store_true",
    )
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (self.split_pairs or self.split_lanes or self.split_runs):
            raise UsageError(
                "Choose how to split: --split-pairs, --split-lanes or --split-runs."
            )


@dataclass(frozen=True, kw_only=True)
class ReadsSubsetParams(Params):
    """A random fraction of the reads as ``<input>_subset.bam``, optionally
    limited to a region or gene; or with ``wes`` the reads in the reference
    library's exome (WES) regions for the input's build as ``<input>_WES.bam``
    (``<input>_WES_subset.bam`` with a fraction too). ``fraction`` or ``wes``
    is required."""

    COMMAND = "reads subset"

    input: Path = input_param("BAM or CRAM to extract from.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()
    fraction: float | None = param(
        None,
        help=EXTRACT_CLI_HELP["arg_fraction"],
        flags=("--fraction", "-f"),
        doc="Fraction of the reads to keep, e.g. 0.1 for 10%.",
    )
    wes: bool = param(
        False,
        help=EXTRACT_CLI_HELP["arg_wes"],
        action="store_true",
        doc="Keep only the reads in the reference library's exome (WES) regions "
        "for the input's build (GRCh37 or GRCh38), matched to its contig names.",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
        may_name_file=True,
    )
    gene: str | None = _gene_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.fraction is None and not self.wes:
            raise UsageError("--fraction or --wes is required.")
        if self.fraction is not None and not 0 < self.fraction <= 1:
            raise UsageError("--fraction must be above 0 and at most 1.")
        if self.wes and (self.region or self.gene):
            raise UsageError(
                "--wes selects the exome regions; it takes no --region or --gene."
            )


@dataclass(frozen=True, kw_only=True)
class ReadsRepairParams(Params):
    """Copy an FTDNA BAM or CRAM to a BAM whose read names have no spaces
    (``FTDNA read 7`` becomes ``FTDNA:read:7``), so GATK and other tools
    accept it. A CRAM is decoded with ``ref``, else the reference it names."""

    COMMAND = "reads repair"

    input: Path = input_param("The FTDNA BAM or CRAM to repair.")
    output: Path | None = param(
        None,
        help="Output repaired BAM path. Defaults to <outdir>/<input>_repaired.bam.",
        doc="Repaired BAM to write; not the input itself.",
        path="file",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class ReadsArchiveParams(Params):
    """Archive a single-end FASTQ or a synchronized pair without changing the input."""

    COMMAND = "reads archive"

    r1: Path = param(doc="First or only FASTQ; plain, gzip or BGZF.", path="file")
    r2: Path | None = param(None, doc="Matching read 2 FASTQ.", path="file")
    output: Path = param(doc="New .wgfq archive to write.", path="file", writes=True)

    def write_folders(self) -> Iterator[Path]:
        yield self.output.expanduser().parent


@dataclass(frozen=True, kw_only=True)
class ReadsRestoreParams(Params):
    """Verify a FASTQ archive and restore the original, uncompressed FASTQ bytes."""

    COMMAND = "reads restore"

    input: Path = input_param("The .wgfq archive to restore.")
    output: Path = param(
        doc="New plain FASTQ for read 1 (or single-end reads).",
        path="file",
        writes=True,
    )
    output_r2: Path | None = param(
        None,
        doc="New plain FASTQ for read 2; required for a paired archive.",
        path="file",
        writes=True,
    )

    def write_folders(self) -> Iterator[Path]:
        yield self.output.expanduser().parent
        if self.output_r2 is not None:
            yield self.output_r2.expanduser().parent
