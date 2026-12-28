"""Parameter declarations for the lineage API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.haplogrep_trees import DEFAULT_TREE, TREE_IDS
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.ydna.ystr.panel import PANELS

from .._network import DownloadParams
from .._params import Params, param
from .._shared import (
    depth_param,
    input_param,
    outdir_param,
    ref_param,
    threads_param,
)

_REQUIRED = LOG_MESSAGES["input_required"]


BUILDS = ("hg19", "hg38", "t2t")


def _force_y_param() -> Any:
    return param(
        False,
        help="Run Y-DNA analysis even when the sample is declared or detected female.",
        action="store_true",
    )


def _build_param() -> Any:
    return param(
        None,
        help="Override the detected reference build for this run.",
        choices=BUILDS,
    )


@dataclass(frozen=True, kw_only=True)
class LineageMtParams(DownloadParams):
    """Predict the mtDNA haplogroup with Haplogrep 3 from a BAM/CRAM (chrM
    called first; needs the reference), a VCF, a cFASTA/hFASTA, or a microarray
    RAW file, into ``haplogrep_results.txt``; a missing tree needs ``download``
    permission.
    With ``contamination``, haplocheck also looks for a mixture of
    two haplogroups (``haplocheck_contamination.txt``); on a BAM/CRAM, mutserve's
    calls and per-position read table are kept for ``report``
    (``details.heteroplasmy``, docs/lineage.md). Haplogrep reads
    rCRS positions. CHM13v2.0's original chrM (the rCRS rotated 576 bp, with
    three more differences) is called at every site and mapped onto the rCRS
    through the bundled alignment (``details.mt_reference``); a VCF on it needs
    reference calls at all sites, and ``contamination`` its BAM/CRAM. Another
    chrM that isn't the rCRS is refused: hg19's Yoruba sequence or another
    rotation. One the header MD5, the reference or a VCF's REF alleles can't
    confirm as the rCRS is warned of (``mt_reference_unconfirmed``). Microarray
    RAW files are scored from their called rCRS chrM positions via HSD Range
    without needing a reference FASTA, samtools, or bcftools."""

    COMMAND = "lineage mt"

    input: Path = input_param(
        "BAM, CRAM, VCF, cFASTA, hFASTA, or microarray RAW file with chrM/MT.",
        _REQUIRED,
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    ref: Path | None = ref_param()
    build: str | None = _build_param()
    outdir: Path | None = outdir_param()
    tree: str | None = param(
        None,
        help=f"Haplogrep 3 tree(s) (default: {DEFAULT_TREE}; {', '.join(TREE_IDS)}, or [mt_trees.<id>]). "
        "mitotree-rcrs: non-commercial; mitoleaf-rcrs: MIT; yfull-mtree-rcrs always runs.",
        config_key="haplogrep_tree",
        exclusive="tree",
    )
    tree_file: Path | None = param(
        None,
        help="Haplogrep 3 tree.yaml or folder (overrides --tree).",
        path="file_or_directory",
        exclusive="tree",
    )
    contamination: bool = param(
        False,
        help="Check mtDNA contamination with haplocheck; keeps BAM/CRAM heteroplasmy calls for `report` (VCF needs FORMAT/AF).",
        action="store_true",
    )
    closest: int | None = param(
        None,
        help="Also list the N (default 10) closest published mitogenomes in "
        "mitoLEAF Table S4, with every tie at the Nth; needs --contamination "
        "on a BAM/CRAM, or an all-sites VCF, gVCF or consensus FASTA.",
        metavar="N",
        minimum=1,
        bare_value=10,
        doc="Rank the N closest mitoLEAF Table S4 records (the CLI's bare "
        "--closest means 10); needs ``contamination`` on a BAM/CRAM, or an "
        "all-sites VCF, gVCF or consensus FASTA, on the rCRS, and the installed "
        "table (``data get mitoleaf`` or ``download``). Writes "
        "``closest_mitogenomes.tsv`` and ``details.closest_mitogenomes``; "
        "rules in docs/mitochondrial-comparison.md.",
    )
    threads: int | None = threads_param()
    haplogrep_path: str | None = param(
        None,
        help="Path to the Haplogrep 3 executable or JAR (optional if in PATH)",
        config_key="haplogrep_executable",
        local_only=True,
    )
    haplocheck_path: str | None = param(
        None,
        help="Path to the haplocheck executable or JAR (optional if in PATH)",
        config_key="haplocheck_executable",
        local_only=True,
    )
    qc_min_depth: float | None = depth_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        if self.tree_file is not None:
            from wgsextract_cli.core.haplogrep_trees import tree_file_dependencies

            for dep in tree_file_dependencies(self.tree_file):
                yield ("tree_file", dep)


@dataclass(frozen=True, kw_only=True)
class LineageYParams(DownloadParams):
    """Predict the Y haplogroup with the bundled native Yleaf from a BAM, CRAM,
    cFASTA or VCF/BCF, or with independent Clade Finder-style scoring, the
    default for a microarray file, which must state its genome build.
    Outputs go to ``yleaf/`` or ``clade_finder/`` in the output folder."""

    COMMAND = "lineage y"

    input: Path = input_param(
        "BAM, CRAM, cFASTA, VCF/BCF, or a microarray file.", _REQUIRED
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    force: bool = _force_y_param()
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    pos_file: Path | None = param(
        None, help="Yleaf position file (optional)", path="file"
    )
    build: str | None = _build_param()
    tree: str | None = param(
        None,
        help="Y tree(s): yfull (default/config), theytree, ftdna, isogg (frozen 2020), or [y_trees.<id>].",
        config_key="y_tree",
        exclusive="tree",
    )
    tree_file: Path | None = param(
        None,
        help="A Yleaf-format tree JSON to use instead of --tree, with its "
        "markers in --pos-file; QC1 backbone checks are skipped.",
        path="file",
        exclusive="tree",
    )
    engine: str | None = param(
        None,
        help="Scoring engine (default: yleaf for sequencing; clade-finder for microarray files). "
        "yleaf: fast targeted caller for modern 15x-30x WGS and BigY. "
        "callysnps: recommended for ancient DNA (aDNA) and low-pass (<5x) WGS; retains C>T/G>A "
        "sites with deamination heuristics, YFull TMRCA gap penalties, terminal-split tolerance, "
        "and optional --sample-age. "
        "clade-finder: positives minus negatives from root to clade; independent "
        "Clade Finder-style scoring, not YSEQ parity.",
        choices=("yleaf", "callysnps", "clade-finder"),
    )
    sample_age: int | None = param(
        None,
        help="callYsnps: archaeological sample age in years before 2000; excludes "
        "haplogroups formed after this age (requires a tree with TMRCA ages, e.g. yfull).",
    )
    tmrca_file: Path | None = param(
        None,
        help="callYsnps: optional two-column TSV of haplogroup TMRCA ages (years BP) "
        "for gap-penalty and --sample-age scoring on trees without bundled TMRCAs.",
        path="file",
    )
    cross_check: bool = param(
        False,
        help="Also score Yleaf's evidence with clade-finder and record whether "
        "they agree; Yleaf's result stays the main one.",
        action="store_true",
    )
    min_reads: int | None = param(
        None,
        doc="Reads needed at a marker (default: 10 for yleaf/clade-finder, 1 for callysnps); "
        "VCF requires AD, DP or callable-block MIN_DP.",
    )
    base_quality: int = param(
        20, doc="Minimum read base quality; VCF also checks GQ when present."
    )
    base_majority: int = param(
        90, doc="Percentage of reads at a marker that must agree on the base."
    )
    min_score: float = param(
        0.95, doc="Minimum Yleaf QC score (not used by clade-finder)."
    )
    ancient: bool = param(
        False,
        help="Use ancient-DNA marker tables for low-pass Y tree placement.",
        action="store_true",
    )
    no_ref_inference: bool = param(
        False,
        help="VCF: use explicit genotypes only; otherwise --ref supplies bases "
        "inside callable reference blocks, never at unassessed sites.",
        action="store_true",
        exclusive="reference-inference",
    )
    assume_reference: bool = param(
        False,
        help="VCF: assume --ref at absent markers for upstream Yleaf parity. "
        "Unsafe for variant-only or low-coverage VCFs: may bias the haplogroup.",
        action="store_true",
        exclusive="reference-inference",
    )
    qc_min_depth: float | None = depth_param()


@dataclass(frozen=True, kw_only=True)
class YStrParams(Params):
    """Call Y-STR repeat counts from a BAM/CRAM into ``ystr/`` (a table and a
    FamilyTreeDNA-order CSV), optionally comparing against a local FTDNA CSV."""

    COMMAND = "lineage y-str"

    input: Path = input_param("Indexed BAM or CRAM.", _REQUIRED)
    force: bool = _force_y_param()
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    panel: str = param(
        "Y-111",
        help="Marker panel: FamilyTreeDNA Y-12 to Y-111, PowerPlex Y23, "
        "Yfiler Plus, extended (uncalibrated HipSTR additions), or all (default: Y-111).",
        choices=PANELS,
    )
    build: str | None = _build_param()
    compare: Path | None = param(
        None,
        help="Local FamilyTreeDNA Y-STR CSV export to compare calls against "
        "(writes concordance TSV and JSON beside the usual outputs).",
        metavar="FTDNA_CSV",
        path="file",
    )
    min_reads: int = param(
        2, help="Spanning reads needed to support a repeat count (default: 2)."
    )
    min_fraction: float = param(
        0.6, help="Share of spanning reads that must agree (default: 0.6)."
    )
    min_mapq: int = param(
        20, help="Minimum mapping quality for single-copy markers (default: 20)."
    )


@dataclass(frozen=True, kw_only=True)
class YPrivateParams(DownloadParams):
    """List candidate private (novel) Y SNVs: called chrY SNVs, inside the
    bundled Poz callable mask, that are in no installed marker set (the
    YBrowse snapshot on GRCh38, the YFull YTree positions on GRCh38 and T2T)
    and pass strict allele-fraction, read and quality gates. Outputs go to
    ``y_private/``. They are candidates to confirm, not proven private SNPs."""

    COMMAND = "lineage y-private"

    input: Path = input_param(
        "Indexed BAM or CRAM, cFASTA, or VCF/BCF with FORMAT/AD.", _REQUIRED
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    force: bool = _force_y_param()
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    build: str | None = param(
        None,
        help="Y build of a VCF whose header has no chrY length: hg38 or t2t.",
        choices=("hg38", "t2t"),
    )
    min_af: float = param(
        0.9,
        help="Lowest share of reads (FORMAT/AD) carrying the ALT allele "
        "(default: 0.9).",
        minimum=0,
    )
    min_alt_reads: int = param(
        10, help="Fewest reads carrying the ALT allele (default: 10).", minimum=1
    )
    min_qual: float = param(30.0, help="Lowest variant QUAL (default: 30).", minimum=0)
    min_mapq: int = param(
        20,
        help="BAM/CRAM: lowest read mapping quality counted (default: 20).",
        minimum=0,
    )
    base_quality: int = param(
        20,
        help="BAM/CRAM: lowest base quality counted (default: 20).",
        minimum=0,
    )
    qc_min_depth: float | None = depth_param()
