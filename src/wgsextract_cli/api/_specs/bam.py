"""Parameter declarations for the bam API and command runners."""

from __future__ import annotations

from dataclasses import MISSING, dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import mimalloc
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.messages import CLI_HELP
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import (
    input_param,
    memory_param,
    optional_input_param,
    outdir_param,
    ref_param,
    threads_param,
)

MIMALLOC_SETTINGS = mimalloc.SETTINGS

# SAM-spec @RG PL values.
UBAM_PLATFORMS = (
    "ILLUMINA",
    "DNBSEQ",
    "ELEMENT",
    "ULTIMA",
    "PACBIO",
    "ONT",
    "IONTORRENT",
    "LS454",
    "SOLID",
    "CAPILLARY",
)


_INPUT_DOC = "BAM or CRAM file."


_GENE_HELP = "Filter by Gene Name (e.g. BRCA1, KCNQ2)"


_GENE_DOC = (
    "A gene name (e.g. BRCA1) to limit the output to, looked up in the reference "
    "library's gene map (hg19/hg38 only); the region wins when both are set."
)


def _region_param() -> Any:
    return param(
        None,
        help=CLI_HELP["arg_region"],
        flags=("-r", "--region"),
        doc="Region (chrY:10000-20000), comma-separated regions, or a BED file "
        "to limit the output to.",
        may_name_file=True,
    )


def _gene_param() -> Any:
    return param(None, help=_GENE_HELP, doc=_GENE_DOC)


def _fastq_param(help: str, doc: str, required: bool) -> Any:
    """An output FASTQ: a bare name goes in outdir, a path is used as given."""
    return param(
        MISSING if required else None,
        help=help,
        doc=doc + " to write: a bare name goes in outdir, a path is used as given.",
        may_name_file=True,
    )


@dataclass(frozen=True, kw_only=True)
class _InputParams(Params):
    input: Path = input_param(_INPUT_DOC)


@dataclass(frozen=True, kw_only=True)
class _ConvertParams(_InputParams):
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()


@dataclass(frozen=True, kw_only=True)
class BamSortParams(_ConvertParams):
    """Coordinate-sort and index the input as ``<input>_sorted.bam`` (or
    ``.cram``), optionally limited to a region or gene. A whole-file sort first
    checks that the temporary and final files fit on disk."""

    COMMAND = "bam sort"

    memory: str | None = memory_param()
    region: str | None = _region_param()
    gene: str | None = _gene_param()


@dataclass(frozen=True, kw_only=True)
class BamIndexParams(_InputParams):
    """Index the input in place (``.bai`` or ``.crai``)."""

    COMMAND = "bam index"


@dataclass(frozen=True, kw_only=True)
class BamUnindexParams(_InputParams):
    """Delete the input's index files (``.bai``, ``.crai``, ``.csi``)."""

    COMMAND = "bam unindex"
    DELETES = True


@dataclass(frozen=True, kw_only=True)
class BamUnsortParams(_InputParams):
    """A name-sorted copy as ``<input>_unsorted.bam`` (or ``.cram``): Picard
    and GATK's queryname order (``SO:queryname``), so mates sit side by side
    as in an interleaved FASTQ. An unaligned BAM is refused: its reads are in
    this order already."""

    COMMAND = "bam unsort"

    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()


@dataclass(frozen=True, kw_only=True)
class BamToCramParams(_ConvertParams):
    """Convert to an indexed ``<input>.cram``, optionally limited to a region
    or gene."""

    COMMAND = "bam to-cram"

    region: str | None = _region_param()
    gene: str | None = _gene_param()
    cram_version: str = param(
        "3.0",
        help="CRAM version to output (default: 3.0 for better compatibility)",
        choices=("2.1", "3.0", "3.1"),
    )
    mimalloc: str | None = param(
        None,
        help="Windows CRAM 3.1: use the installed native mimalloc encoder (auto) "
        "or system allocator (off). Default: config mimalloc, else auto.",
        doc="Only native Windows CRAM 3.1 encoding with a local reference uses "
        "the validated samtools-mimalloc variant; unavailable variants fall back "
        "to samtools. The compatibility default CRAM 3.0 is unchanged.",
        choices=MIMALLOC_SETTINGS,
        config_key="mimalloc",
    )


@dataclass(frozen=True, kw_only=True)
class BamToBamParams(_ConvertParams):
    """Convert to an indexed ``<input>.bam``, optionally limited to a region or
    gene."""

    COMMAND = "bam to-bam"

    region: str | None = _region_param()
    gene: str | None = _gene_param()


@dataclass(frozen=True, kw_only=True)
class BamUnalignParams(_ConvertParams):
    """Write the reads back to paired FASTQs, name-sorted so mates line up:
    ``<input>_R1.fastq.gz`` and ``_R2`` unless ``r1``/``r2`` name them.
    Reads without a mate go to ``se`` when set. Warns when the input has more
    than one read group, which FASTQ can't keep apart."""

    COMMAND = "bam unalign"

    memory: str | None = memory_param()
    r1: str | None = _fastq_param(
        "Read 1 FASTQ to write (a bare name goes in --outdir; default: "
        "<input>_R1.fastq.gz)",
        "Read 1 FASTQ (default ``<input>_R1.fastq.gz``)",
        False,
    )
    r2: str | None = _fastq_param(
        "Read 2 FASTQ to write (a bare name goes in --outdir; default: "
        "<input>_R2.fastq.gz)",
        "Read 2 FASTQ (default ``<input>_R2.fastq.gz``)",
        False,
    )
    se: str | None = _fastq_param(
        "FASTQ for reads without a mate (a bare name goes in --outdir)",
        "FASTQ for reads without a mate",
        False,
    )
    region: str | None = _region_param()
    gene: str | None = _gene_param()


@dataclass(frozen=True, kw_only=True)
class BamIdentifyParams(_InputParams):
    """Identify the reference the input was aligned to: the ``reference_md5_signature``
    metric is the MD5 of its sequence names and lengths. With ``header`` the
    full header is also printed."""

    COMMAND = "bam identify"

    ref: Path | None = ref_param()
    header: bool = param(
        False,
        help="Also print the full header (samtools view -H): its @HD, @SQ, @RG, "
        "@PG and @CO lines.",
        action="store_true",
    )


@dataclass(frozen=True, kw_only=True)
class BamMergeParams(Params):
    """Merge coordinate-sorted BAM/CRAM files of one sample aligned to the
    same reference (lanes, or several flow-cell runs) into one indexed file.

    Each run keeps its own read group, all with one sample name (SM) and
    platform (PL): an input without ``@RG`` lines gets one named after its
    file. Identical ``@RG`` lines in several inputs are one read group;
    conflicting ones get distinct IDs, with a warning. Inputs naming different
    samples or platforms, or repeating each other's reads, are refused.
    Methylation (MM/ML) and other tags are kept. Reports each input's and the
    merged file's autosomal depth."""

    COMMAND = "bam merge"

    inputs: tuple[Path, ...] = param(
        help="Coordinate-sorted BAM/CRAM files aligned to the same reference.",
        metavar="FILE",
        path="file",
        positional=True,
        required_message="bam merge needs at least two input files.",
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
class BamToUbamParams(Params):
    """A queryname-sorted unaligned BAM, as GATK's pipelines start from
    (``<input>_unaligned.bam``), from an aligned ``input`` (read-describing
    tags kept, alignments dropped) or FASTQ ``r1`` and optional ``r2``. Input
    without read groups gets one from ``sample``, ``library`` and
    ``platform``, with flowcell and lane parsed from the read names."""

    COMMAND = "bam to-ubam"
    UI_INPUT_ALTERNATIVES = (("input",), ("r1", "r2"))

    input: Path | None = optional_input_param(
        "Aligned BAM or CRAM file; set it or r1, not both."
    )
    r1: Path | None = param(
        None,
        help="Read 1 FASTQ (instead of an aligned --input BAM/CRAM).",
        path="file",
    )
    r2: Path | None = param(None, help="Read 2 FASTQ for paired-end --r1.", path="file")
    sample: str | None = param(
        None,
        help="Sample name (SM) for FASTQ input, or for a BAM/CRAM without @RG "
        "lines (default: the input file name).",
        sample_role="output_label",
    )
    library: str = param("lib1", help="Library name (LB) for a new read group.")
    platform: str | None = param(
        None,
        help="Sequencing platform (PL) for a new read group (default: detected "
        "from the read names).",
        choices=UBAM_PLATFORMS,
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_read_group_value("--sample", self.sample)
        validate_read_group_value("--library", self.library)
        if (self.input is None) == (self.r1 is None):
            raise UsageError(
                "Pass either --input (aligned BAM/CRAM) or --r1 [--r2] (FASTQ)."
            )
        if self.r2 is not None and self.r1 is None:
            raise UsageError("--r2 needs --r1.")
