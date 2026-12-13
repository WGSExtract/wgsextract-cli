"""Parameter declarations for clinical/PGx/callability/PGS health commands."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.acmg import require_opt_in
from wgsextract_cli.core.paths import absolute_path, append_suffix
from wgsextract_cli.core.utils import UsageError

from ..._network import DownloadParams
from ..._params import param
from ..._shared import (
    check_confidence,
    confidence_depth_param,
    confidence_gq_param,
    input_param,
    outdir_param,
    ref_param,
)
from ...vcf_specs.shared import (
    _AnnotatorParams,
    _resource_param,
    _vcf_input_param,
    _VcfFileParams,
)


@dataclass(frozen=True, kw_only=True)
class HealthAcmgParams(_AnnotatorParams):
    """Research-only ACMG/AMP classes from fastVEP for a ``annotate vep`` (vep-rs)
    VCF, as ``acmg_annotated.vcf.gz`` (INFO ACMG_CLASS, ACMG_CRITERIA,
    ACMG_TRANSCRIPT) and ``acmg_summary.json``. Not a diagnosis. Refused
    unless ``research_acmg`` is set; GRCh38 only."""

    COMMAND = "health acmg"

    research_acmg: bool = param(
        False,
        help="Required: confirm these automated classes are for research "
        "only, not a diagnosis.",
        action="store_true",
    )
    sa_dir: Path | None = param(
        None,
        help="Folder of fastVEP databases (fastvep sa-build): ClinVar, its "
        "protein index, gnomAD, gene constraint, ClinGen, REVEL, SpliceAI, phyloP.",
        path="directory",
        config_key="acmg_sa_dir",
    )
    gff3: Path | None = _resource_param(
        "Ensembl GRCh38 GFF3 (Homo_sapiens.GRCh38.116.gff3.gz).", "acmg_gff3"
    )
    site_data: str = param(
        "library",
        help="Where gnomAD and SpliceAI come from: library (the --sa-dir "
        "databases), per-run (only the input's sites, read from gnomAD's and "
        "Ensembl's indexed files and cached in the folder's sites/). Explicit "
        "per-run consent sends input-derived variant positions to Google Cloud "
        "Storage and Ensembl. Default: library, offline; auto is an offline alias.",
        choices=("auto", "library", "per-run"),
    )

    def preflight(self) -> None:
        require_opt_in(self.research_acmg)

    def _acmg_inputs(self) -> Iterator[tuple[str, Path]]:
        """The databases folder and GFF3 the run reads, configured or found
        through the library as the command finds them: the folder first, so
        a server refuses it before the manifest in it is read."""
        from wgsextract_cli.api._params import with_config_defaults
        from wgsextract_cli.core import acmg_data
        from wgsextract_cli.core.paths import expand_path
        from wgsextract_cli.core.reference_resolver import library_roots
        from wgsextract_cli.core.utils import WGSExtractError

        filled = with_config_defaults(self)
        sa_dir = acmg_data.acmg_sa_dir(library_roots(filled.ref).root, filled.sa_dir)
        if sa_dir is not None:
            yield "sa_dir", sa_dir
        if filled.gff3 is not None:
            yield "gff3", Path(expand_path(filled.gff3))
        elif sa_dir is not None:
            from wgsextract_cli.core import online_only

            try:
                with online_only.local_reads_only():
                    gff3 = acmg_data.recorded_gff3(sa_dir)
            except WGSExtractError:
                gff3 = None  # the run reports the unreadable or online-only manifest
            if gff3 is not None:
                yield "gff3", gff3

    def _site_data_paths(self) -> tuple[Path | None, Path | None]:
        """With gnomAD and SpliceAI read per run: the databases folder's
        sites/ cache, which the run writes, and the library's SpliceAI VCF,
        which it reads."""
        from wgsextract_cli.api._params import with_config_defaults
        from wgsextract_cli.core import acmg_data, online_only
        from wgsextract_cli.core.reference_resolver import library_roots
        from wgsextract_cli.core.utils import WGSExtractError

        if self.site_data != "per-run":
            return None, None
        filled = with_config_defaults(self)
        root = library_roots(filled.ref).root
        sa_dir = acmg_data.acmg_sa_dir(root, filled.sa_dir)
        chosen: str | None = None
        if sa_dir:
            try:
                with online_only.local_reads_only():
                    raw = acmg_data.load_manifest(sa_dir).get("spliceai_file")
                chosen = raw if isinstance(raw, str) and raw else None
            except WGSExtractError:
                chosen = None
        return (
            sa_dir / acmg_data.SITES_CACHE if sa_dir is not None else None,
            Path(chosen)
            if chosen
            else acmg_data.library_spliceai_path(root)
            if root
            else None,
        )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        for name, path in self._acmg_inputs():
            if getattr(self, name) is None:
                yield name, path
        for site_path in self._site_data_paths():
            if site_path is not None:
                yield "site_data", site_path
        _, spliceai = self._site_data_paths()
        if spliceai is not None:
            yield "site_data", Path(f"{spliceai}.tbi")

    def write_folders(self) -> Iterator[Path]:
        # fastVEP saves its transcript cache beside the GFF3.
        for name, path in self._acmg_inputs():
            if name == "gff3":
                yield path.parent
        cache, _ = self._site_data_paths()
        if cache is not None:
            yield cache


@dataclass(frozen=True, kw_only=True)
class HealthPgxParams(_VcfFileParams, DownloadParams):
    """Star-allele diplotypes and drug-response phenotypes from a GRCh38 VCF
    with PharmCAT: ``<stem>.report.html``, ``.report.json`` and
    ``.phenotype.json``. Research only, not medical advice. Missing PharmCAT
    reference FASTA needs ``download``; no sample data is sent to its public
    reference publisher."""

    COMMAND = "health pgx"

    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    # Local only: <ref>/pharmcat holds the pipeline it runs.
    ref: Path | None = ref_param(local_only=True)
    pharmcat_dir: Path | None = param(
        None,
        help="Extracted PharmCAT pipeline release (default: <reference "
        "library>/pharmcat).",
        path="directory",
        config_key="pharmcat_directory",
        local_only=True,
    )
    absent_to_ref: bool = param(
        False,
        help="Treat positions absent from the VCF as reference. Only for a "
        "whole-genome variants-only VCF. Incompatible with --alignment.",
        action="store_true",
    )
    alignment: Path | None = param(
        None,
        help="Indexed BAM/CRAM of the same sample, for reference evidence at absent "
        "PharmCAT sites. Overrides any companion gVCF.",
        path="file",
        metavar="BAM/CRAM",
    )
    alignment_reference: Path | None = param(
        None,
        help="Indexed GRCh38 FASTA used for --alignment (default: the unique local "
        "reference-library FASTA matching its contig names and lengths).",
        path="file",
        metavar="FASTA",
    )
    outside_call: tuple[Path, ...] | None = param(
        None,
        help="PharmCAT outside-call file (gene<TAB>diplotype), e.g. from "
        "`health cyp2d6` or `health hla`. Repeatable; one call per gene.",
        metavar="FILE",
        path="file",
        action="append",
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        check_confidence(self)
        if self.alignment is not None and self.absent_to_ref:
            raise UsageError("--alignment and --absent-to-ref cannot be used together.")
        if self.alignment_reference is not None and self.alignment is None:
            raise UsageError("--alignment-reference requires --alignment.")
        if self.alignment is not None and "##idx##" in str(self.alignment):
            raise UsageError(
                "--alignment requires a BAM/CRAM path without an inline index."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core.alignment.samtools_commands import (
            alignment_index_candidates,
        )
        from wgsextract_cli.core.ref_library.assets import reference_dict_path

        yield from super().implied_paths()
        if self.alignment is not None:
            path = self.alignment
            if ".." in path.parts:
                path = absolute_path(path)
                yield "alignment", path
            for index in alignment_index_candidates(path):
                yield "alignment_index", index
        if self.alignment_reference is not None:
            path = self.alignment_reference
            if ".." in path.parts:
                path = absolute_path(path)
                yield "alignment_reference", path
            for suffix in (".fai", ".gzi"):
                yield "alignment_reference_index", append_suffix(path, suffix)
            yield "alignment_reference_dictionary", Path(reference_dict_path(path))


@dataclass(frozen=True, kw_only=True)
class HealthCallabilityParams(_VcfFileParams):
    """Which coding exons of a gene list the sample's reference evidence (a
    gVCF) could read, as ``exon_callability.tsv`` (one row per exon) and
    ``exon_callability.json`` (per gene, with the sources and thresholds).
    The input is a gVCF, or a VCF whose caller also wrote one
    (``--reference-evidence gvcf``). A technical result, not a clinical test:
    see docs/exon-callability.md."""

    COMMAND = "health callability"

    vcf_input: Path | None = _vcf_input_param(
        "Input gVCF, or a VCF whose caller wrote one (--reference-evidence gvcf)."
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    gene_list: str | None = param(
        None,
        help="Built-in ACMG list, gene TSV or BED (default: config report_gene_list, else acmg-sf-3.3).",
        metavar="LIST",
        config_key="report_gene_list",
        may_name_file=True,
    )
    genes: tuple[str, ...] = param(
        (), help="Comma-separated gene symbols (repeatable).", action="append"
    )
    gene_file: Path | None = param(
        None,
        help="Gene symbols, separated by whitespace or commas; # starts a comment.",
        path="file",
        metavar="FILE",
    )
    panel: Path | None = param(
        None,
        help="Genes in a wgsextract.panel/1 file (TOML or JSON).",
        path="file",
        metavar="FILE",
    )
    exons: Path | None = param(
        None,
        help="Exon model TSV override (default: bundled exons or GRCh38 MANE).",
        metavar="FILE",
        path="file",
    )
    ref: Path | None = param(
        None,
        help="Reference library folder (default: config reference_library).",
        path="directory",
        shared=True,
    )
    download: bool = param(
        False,
        help="Fetch missing GRCh38 MANE exons from WGSExtract GitHub; sends no sample data.",
        action="store_true",
    )
    flank: int = param(
        2,
        help="Intronic bases assessed on each side of a coding exon, 0-50 "
        "(default 2: the splice-site dinucleotides)",
        minimum=0,
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        object.__setattr__(self, "genes", tuple(self.genes or ()))
        super().__post_init__()
        if not 0 <= self.flank <= 50:
            raise UsageError("--flank must be between 0 and 50.")
        check_confidence(self)

    @property
    def has_gene_selection(self) -> bool:
        return bool(self.genes or self.gene_file or self.panel)

    def preflight(self) -> None:
        if self.has_gene_selection and self.explicitly_set("gene_list"):
            raise UsageError(
                "Use --gene-list or --genes, --gene-file and --panel, not both."
            )

    def write_folders(self) -> Iterator[Path]:
        yield from super().write_folders()
        if self.download and self.exons is None:
            from wgsextract_cli.core.panel_reference import MANE_NAME, panel_asset_path

            yield panel_asset_path(self.ref, MANE_NAME).parent


@dataclass(frozen=True, kw_only=True)
class HealthPgsParams(DownloadParams):
    """Score one sample's VCF on the specified build. Research only, not
    medical advice. Explicit calls and reference blocks are supported; a
    variants-only VCF needs a matching confident BED and reference FASTA to
    infer absent reference calls. Custom scoring files take precedence over
    Catalog selection."""

    COMMAND = "health pgs"

    input: Path = input_param("Single-sample VCF/gVCF, or choose --sample.")
    build: Literal["GRCh37", "GRCh38"] = param(
        help="Input/scoring coordinate build (must match).",
        choices=("GRCh37", "GRCh38"),
    )
    pgs_id: str | None = param(
        None,
        help="Catalog PGS ID; uncurated IDs carry a warning.",
        exclusive="selection",
    )
    pgs_ids: tuple[str, ...] = param(
        (),
        help="Catalog PGS IDs to score together.",
        metavar="PGS_ID",
        exclusive="selection",
    )
    trait: str | None = param(
        None, help="Curated trait (see docs/pgs.md).", exclusive="selection"
    )
    scoring_file: Path | None = param(
        None,
        help="Own scoring TSV[.gz], overriding Catalog selection.",
        path="file",
        config_key="pgs_scoring_file",
    )
    sample: str | None = param(
        None,
        help="VCF sample name (required for multi-sample files).",
        sample_role="input_selector",
    )
    plink2_check: bool = param(
        False,
        help="Cross-check the matched-set sum with installed plink2 (no imputation).",
        action="store_true",
    )
    keep_ambiguous: bool | None = param(
        None,
        help="Keep A/T and C/G SNPs only if their forward strand was independently verified.",
        action="boolean_optional",
        config_key="pgs_keep_ambiguous",
    )
    confident_bed: Path | None = param(
        None,
        help="Same-sample/build confident BED: absent SNPs within it are reference calls (needs --ref).",
        path="file",
    )
    ref: Path | None = param(
        None,
        help="Indexed reference FASTA, for confident BED/gVCF reference calls.",
        path="file",
        shared=True,
        config_key="reference_fasta",
    )
    min_match: float | None = param(
        None,
        help="Minimum matched fraction for percentile eligibility (default 0.75).",
        config_key="pgs_min_match",
        minimum=0,
    )
    outdir: Path | None = outdir_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.pgs_id and not re.fullmatch(r"PGS[0-9]{6}", self.pgs_id):
            raise UsageError("--pgs-id must look like PGS000018.")
        if self.pgs_id and self.trait:
            raise UsageError("Choose --pgs-id or --trait, not both.")
        if self.pgs_ids:
            if self.pgs_id or self.trait:
                raise UsageError("Use --pgs-ids without --pgs-id or --trait.")
            if any(not re.fullmatch(r"PGS[0-9]{6}", pgs_id) for pgs_id in self.pgs_ids):
                raise UsageError("Each --pgs-ids entry must look like PGS000018.")
            if len(set(self.pgs_ids)) != len(self.pgs_ids):
                raise UsageError("--pgs-ids must not contain duplicates.")
        if self.min_match is not None and (
            not math.isfinite(self.min_match) or not 0 <= self.min_match <= 1
        ):
            raise UsageError("--min-match must be a fraction between 0 and 1.")

    def write_folders(self) -> Iterator[Path]:
        # A calibrated score downloads its references into the library.
        if self.build != "GRCh38":
            return
        from wgsextract_cli.core import ancestry_reference, pgs_reference
        from wgsextract_cli.core.paths import expand_path

        from ..._params import with_config_defaults

        ref = with_config_defaults(self).ref
        ref_path = expand_path(ref) if ref else None
        yield pgs_reference.folder(pgs_reference.library_for(ref_path))
        yield ancestry_reference.folder(ancestry_reference.library_for(ref_path))
