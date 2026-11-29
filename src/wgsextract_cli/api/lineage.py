"""``lineage``: mtDNA haplogroups (Haplogrep 3), Y haplogroups (native Yleaf),
Y-STR repeat counts and candidate private Y SNVs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.haplogrep_trees import DEFAULT_TREE, TREE_IDS
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.ydna.ystr.panel import PANELS

from ._network import DownloadParams
from ._params import Params, param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import (
    depth_param,
    input_param,
    outdir_param,
    ref_param,
    threads_param,
)

_REQUIRED = LOG_MESSAGES["input_required"]
BUILDS = ("hg19", "hg38", "t2t")


def _build_param() -> Any:
    return param(
        None,
        help="Override the detected reference build for this run.",
        choices=BUILDS,
    )


@dataclass(frozen=True, kw_only=True)
class MtHaplogroupParams(DownloadParams):
    """Predict the mtDNA haplogroup with Haplogrep 3 from a BAM/CRAM (chrM
    called first; needs the reference) or a VCF, into
    ``haplogrep_results.txt``; a missing tree needs ``download`` permission.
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
    confirm as the rCRS is warned of (``mt_reference_unconfirmed``)."""

    COMMAND = "lineage mt-haplogroup"

    input: Path = input_param("BAM, CRAM or VCF with chrM/MT.", _REQUIRED)
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    tree: str | None = param(
        None,
        help=f"Haplogrep 3 tree (default: config haplogrep_tree, else {DEFAULT_TREE}"
        ", PhyloTree 17 Forensic Update). phylotree-rcrs is PhyloTree 17; "
        "mitotree-rcrs is FamilyTreeDNA Mitotree (non-commercial use only).",
        choices=TREE_IDS,
        config_key="haplogrep_tree",
    )
    contamination: bool = param(
        False,
        help="Also check for mtDNA contamination with haplocheck; a BAM/CRAM also "
        "keeps mutserve's heteroplasmy calls for `report`. VCF input needs "
        "heteroplasmy levels (FORMAT/AF).",
        action="store_true",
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


@dataclass(frozen=True, kw_only=True)
class YHaplogroupParams(DownloadParams):
    """Predict the Y haplogroup with the bundled native Yleaf from a BAM, CRAM
    or single-sample VCF/BCF. Outputs go to ``yleaf/`` in the output folder."""

    COMMAND = "lineage y-haplogroup"

    input: Path = input_param("BAM, CRAM or single-sample VCF/BCF.", _REQUIRED)
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    pos_file: Path | None = param(
        None, help="Yleaf position file (optional)", path="file"
    )
    build: str | None = _build_param()
    tree: str | None = param(
        None,
        help="Haplogroup tree: yfull (the pinned YFull YTree release), yfull_v10 "
        "(YFull 10.01), ftdna, isogg, or a config.toml [y_trees.<id>] tree "
        "(default: config y_tree, else yfull).",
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
    min_reads: int = param(
        10,
        doc="Reads needed at a marker; VCF requires AD, DP or callable-block MIN_DP.",
    )
    base_quality: int = param(
        20, doc="Minimum read base quality; VCF also checks GQ when present."
    )
    base_majority: int = param(
        90, doc="Percentage of reads at a marker that must agree on the base."
    )
    min_score: float = param(
        0.95, doc="Minimum QC score of a reported haplogroup prediction."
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
    FamilyTreeDNA-order CSV)."""

    COMMAND = "lineage y-str"

    input: Path = input_param("Indexed BAM or CRAM.", _REQUIRED)
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    panel: str = param(
        "Y-111",
        help="Marker panel: FamilyTreeDNA Y-12 to Y-111, PowerPlex Y23, "
        "Yfiler Plus, or all (default: Y-111).",
        choices=PANELS,
    )
    build: str | None = _build_param()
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
        "Indexed BAM or CRAM, or a single-sample VCF/BCF with FORMAT/AD.", _REQUIRED
    )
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


def mt_haplogroup(
    params: MtHaplogroupParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """mtDNA haplogroup; ``metrics`` holds ``haplogroup`` and
    ``haplogroup_quality`` (plus ``mt_contamination`` and
    ``mt_contamination_level`` with ``contamination``). ``details`` holds the
    full Haplogrep row (``haplogrep``), ``haplogrep_version``, the ``tree``
    (id, version, name), the haplocheck row (``haplocheck``) and, when
    CHM13v2.0's chrM was mapped onto the rCRS, ``mt_reference``."""
    from wgsextract_cli.commands.lineage import run_mt_haplogroup

    return execute(
        params, run_mt_haplogroup, progress=progress, cancel=cancel, check=check
    )


def y_haplogroup(
    params: YHaplogroupParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Y haplogroup; ``metrics`` holds ``haplogroup``, ``haplogroup_marker`` and
    ``qc_score``, ``details["predictions"]`` every Yleaf prediction row and
    ``details["tree"]`` the tree's ``id``, ``name``, ``version``, ``date`` and
    ``license``."""
    from wgsextract_cli.commands._lineage_ydna import run_y_haplogroup

    return execute(
        params, run_y_haplogroup, progress=progress, cancel=cancel, check=check
    )


def y_str(
    params: YStrParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Y-STR calls; ``details["calls"]`` lists every marker with its value and
    read support."""
    from wgsextract_cli.commands._lineage_ystr import run_y_str

    return execute(params, run_y_str, progress=progress, cancel=cancel, check=check)


def y_private(
    params: YPrivateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Candidate private Y SNVs; ``metrics`` holds ``y_private_candidates``,
    ``y_called_snvs`` and ``y_known_snvs``. ``details`` states the
    ``definition``, the ``marker_sets`` used, the ``callable_mask``, the
    ``filters`` and the ``counts`` at each step, and lists the
    ``candidates``."""
    from wgsextract_cli.commands._lineage_yprivate import run_y_private

    return execute(params, run_y_private, progress=progress, cancel=cancel, check=check)
