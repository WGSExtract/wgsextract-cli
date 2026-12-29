"""Parameter declarations for specialist gene, repeat and CNV health commands."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.table_writer import FORMATS, table_format_type

from ..._network import DownloadParams
from ..._params import Params, param
from ..._shared import input_param, outdir_param, ref_param, threads_param
from .._target_cnv_data import mask_cache, mask_cache_paths

SEXES = ("male", "female")


@dataclass(frozen=True, kw_only=True)
class _HealthTypingParams(Params):
    input: Path = input_param(
        "Indexed BAM or CRAM aligned to build 37 or build 38.",
        "--input (a BAM or CRAM file) is required.",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()


@dataclass(frozen=True, kw_only=True)
class HealthCyp2d6Params(_HealthTypingParams):
    """Call CYP2D6 star alleles, including copy-number and CYP2D6/CYP2D7
    hybrids, with Cyrius (about 30x WGS). On GRCh38 with chr22 ALT contigs,
    the locus's reads are first realigned to primary chr22 (needs ``ref``
    and minimap2). Only a PASS call Cyrius matched uniquely becomes a PharmCAT
    outside call. Metrics: ``cyp2d6_genotype``, ``cyp2d6_filter``,
    ``cyp2d6_call_status`` (resolved, unresolved or no_call),
    ``cyp2d6_call_info``, ``cyp2d6_raw_star_alleles``, ``cyp2d6_cnv_group``,
    ``cyp2d6_cyp2d7_copy_number`` (CYP2D6 and CYP2D7 together, normally 4) and
    ``median_depth``."""

    COMMAND = "health cyp2d6"


@dataclass(frozen=True, kw_only=True)
class HealthSmnParams(_HealthTypingParams):
    """Call SMN1, SMN2 and SMN2Δ7–8 copy numbers with SMNCopyNumberCaller for
    spinal muscular atrophy (SMA) carrier screening, not a diagnosis: one SMN1
    copy is a carrier, none is affected; g.27134T>G, linked to "2+0" silent
    carriers, is counted. Short-read WGS of at least 30x only; below 30x
    median depth no calls are reported (files kept as
    ``<stem>.smn.below_min_depth.*``), and non-bwa-like aligners get an
    ``aligner_not_calibrated`` warning. Metrics: ``smn1_copy_number``,
    ``smn2_copy_number``, ``smn2_delta78_copy_number``, ``sma_carrier``,
    ``sma_affected``, ``g27134tg_copy_number``, ``smn_filter``,
    ``median_depth`` and ``coverage_mad``."""

    COMMAND = "health smn"


@dataclass(frozen=True, kw_only=True)
class HealthTargetCnvParams(_HealthTypingParams):
    """Estimate copy-number classes (0, 1, 2, 3+) with heuristic confidence
    from GC-matched autosomal depth in short-read whole-genome sequencing.
    Masked targets require a specialist, except whole curated deletion loci
    with clear depth evidence. This is a screen, not a diagnosis."""

    COMMAND = "health target-cnv"

    input: Path = input_param("Indexed short-read WGS BAM or CRAM.")
    bed: Path = param(
        help="Target intervals in a BED (0-based, end-exclusive; optional name in column 4).",
        path="file",
        metavar="BED",
        required_message="--bed (target intervals) is required.",
    )
    download: bool = param(
        False,
        help="Use exact GIAB v3.5 masks, downloading missing public BEDs from "
        "NCBI into the reference library. No sample data is sent.",
        action="store_true",
        writes=True,
        safe_value=False,
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.download:
            for path in mask_cache_paths():
                yield "ref", path

    def write_folders(self) -> Iterator[Path]:
        if self.download:
            yield mask_cache()


@dataclass(frozen=True, kw_only=True)
class HealthParalogsParams(_HealthTypingParams):
    """Type paralogous loci from an indexed long-read BAM or CRAM, with
    the matching indexed FASTA. Reports locus copy number, gene-specific
    calls and explicit no-calls. ONT is experimental and unvalidated."""

    COMMAND = "health paralogs"

    input: Path = input_param("Indexed PacBio HiFi or ONT whole-genome BAM or CRAM.")
    genes: str | None = param(
        None,
        metavar="LOCI",
        help="Comma-separated Paraphase locus names, e.g. SMN1,PMS2,STRC. "
        "Default: all loci supported by the engine for this reference build.",
    )
    pacbio_licensed_executable: Path | None = param(
        None,
        path="file",
        metavar="PATH",
        local_only=True,
        help="Opt in to a local Paraphase >=3.3.2 executable under the PacBio "
        "Software License Agreement. Every read group must be PL:PACBIO. "
        "Default: Paraphase 3.3.1 (BSD-3-Clause-Clear) from its Pixi environment.",
    )


@dataclass(frozen=True, kw_only=True)
class HealthHlaParams(_HealthTypingParams, DownloadParams):
    """Type HLA class I and II genes with T1K from reads of the MHC, HLA
    decoys and chr6 ALT contigs. Metrics: diplotypes of HLA-A, -B, -C,
    -DRB1, -DQA1, -DQB1, -DPA1 and -DPB1 (None without a confident call) and
    ``ipd_imgt_hla_release``. The outside-call file holds HLA-A and HLA-B."""

    COMMAND = "health hla"

    hla_index: Path | None = param(
        None,
        help="T1K allele index (hla_dna_seq.fa). Default: <reference library>/"
        "downloads/t1k_hla; --download confirms building it from IPD-IMGT/HLA if missing.",
        doc="T1K allele index (hla_dna_seq.fa); None uses the reference "
        "library's downloads/t1k_hla one; download permits building it if missing.",
        metavar="FASTA",
        path="file",
    )

    def _builds_index(self) -> bool:
        return self.hla_index is None

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # Without an index, it is built in the library ``ref`` (or config)
        # names, staged beside it; either may be a symlink elsewhere.
        folder = self._index_folder()
        if folder is not None:
            yield "ref", folder
            yield "ref", folder.parent

    def write_folders(self) -> Iterator[Path]:
        folder = self._index_folder()
        if folder is not None:
            yield folder

    def _index_folder(self) -> Path | None:
        if not self._builds_index():
            return None
        from ..._params import with_config_defaults

        folder = index_folder(with_config_defaults(self).ref)
        return Path(folder) if folder else None


@dataclass(frozen=True, kw_only=True)
class HealthRepeatsParams(_HealthTypingParams):
    """Size disease short tandem repeats (HTT, FMR1, C9ORF72, ...) and flag
    those outside the normal range, with ExpansionHunter for short reads and
    LongTR (or STRkit) for Nanopore and PacBio; not a diagnosis. Metrics:
    ``sex``, ``x_copies``, ``declared_x_copies``, ``repeat_caller``,
    ``disease_repeats``, ``flagged_repeats``, ``unconfirmed_repeats`` and
    ``normal_repeats``. Custom catalogs also record ``unclassified_repeats``
    for sized repeats without a disease classification. The result's
    ``details.repeat_calls`` holds the same per-locus rows as the summary table;
    each flagged repeat is a ``repeat_outside_normal_range`` warning
    (``repeat_unconfirmed`` for a low-support-only finding or an unresolved
    all-weak or incomplete call,
    ``repeat_unavailable`` for NOTCH2NLC on hg19)."""

    COMMAND = "health repeats"

    caller: str | None = param(
        None,
        help="Repeat caller (default: longtr for Nanopore and PacBio reads, "
        "expansionhunter for others). strkit suits Nanopore R9 reads and very "
        "long alleles.",
        choices=("expansionhunter", "longtr", "strkit"),
    )
    catalog: Path | None = param(
        None,
        help="Custom repeat catalog (ExpansionHunter JSON or LongTR/STRkit BED). "
        "Simple loci work across callers; contig names are matched to the input.",
        metavar="FILE",
        path="file",
    )
    catalog_format: str | None = param(
        None,
        help="Source convention for an ambiguous BED catalog.",
        choices=("longtr", "strkit"),
    )
    loci: str | None = param(
        None,
        help="Only size these comma-separated, case-sensitive catalog locus IDs "
        "(example: HTT,FMR1,AR). Targeted files get a separate prefix. "
        "Default: the entire catalog.",
        metavar="ID[,ID...]",
    )
    table_format: str = param(
        "tsv",
        help="Repeat summary table format: tsv or parquet (needs pyarrow). "
        "Default: tsv.",
        flags=("--format",),
        choices=FORMATS,
        cli_type=table_format_type(),
    )
    sex: str | None = param(
        None,
        help="Sample sex (the number of chrX alleles). Default: inferred from "
        "chrX/chrY coverage.",
        choices=SEXES,
    )
    x_copies: int | None = param(
        None,
        help="X chromosome copy count (1 or 2). Default: derive from sample sex.",
        choices=(1, 2),
    )


INDEX_NAME = "t1k_hla"
INDEX_FASTA = "hla_dna_seq.fa"


def index_folder(ref: PathInput | None) -> str | None:
    """The reference library folder holding (or to hold) the T1K index."""
    from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS, download_path
    from wgsextract_cli.core.ref_library.resolver import library_roots

    root = library_roots(ref).resource_root(
        *(str(Path(d, INDEX_NAME, INDEX_FASTA)) for d in DOWNLOAD_DIRS)
    )
    if not root or not Path(root).is_dir():
        return None
    # A complete index wins over a folder left by an interrupted build.
    built = (Path(root, d, INDEX_NAME) for d in DOWNLOAD_DIRS)
    return str(
        next((d for d in built if (d / INDEX_FASTA).is_file()), None)
        or download_path(root, INDEX_NAME)
    )
