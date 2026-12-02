"""VCF annotations parameter declarations and their field helpers."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._network import DownloadParams
from wgsextract_cli.api._params import param, with_config_defaults
from wgsextract_cli.api._shared import (
    check_confidence,
    confidence_depth_param,
    confidence_gq_param,
    dry_run_param,
    force_steps_param,
    gtex_pairs_param,
    ref_param,
    restart_param,
    threads_param,
)
from wgsextract_cli.core.acmg import require_opt_in
from wgsextract_cli.core.paths import absolute_path, append_suffix
from wgsextract_cli.core.utils import UsageError

from .shared import (
    _AnnotatorParams,
    _min_score_param,
    _region_param,
    _resource_param,
    _VcfFileParams,
)


@dataclass(frozen=True, kw_only=True)
class VcfClinvarParams(_AnnotatorParams):
    """ClinVar significance and disease (CLNSIG, CLNDN) as
    ``clinvar_annotated.vcf.gz``; the pathogenic and likely pathogenic calls,
    with sequencing confidence labels, as ``clinvar_pathogenic.vcf.gz``.
    Matching requires an indexed reference FASTA (``ref``, else the library).
    Both copies are reference-normalized; phase-supported SNVs can match MNVs.
    Review status, stars and ClinVar identity remain separate from sequencing
    confidence. Conflicting assertions go to ``clinvar_conflicts.vcf.gz`` and
    their own confidence table, not the consensus pathogenic subset."""

    COMMAND = "vcf clinvar"

    clinvar_file: Path | None = _resource_param(
        "Path to ClinVar VCF data file.", "clinvar_vcf_path"
    )
    sample: str | None = param(None, help="VCF sample for confidence outputs.")
    annotation_only: bool = param(
        False, help="Skip sample confidence outputs.", action="store_true"
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.annotation_only and self.sample is not None:
            raise UsageError("--sample cannot be used with --annotation-only.")
        check_confidence(self)


@dataclass(frozen=True, kw_only=True)
class VcfRevelParams(_AnnotatorParams):
    """REVEL missense pathogenicity scores as ``revel_annotated.vcf.gz``."""

    COMMAND = "vcf revel"

    revel_file: Path | None = _resource_param(
        "Path to REVEL TSV or VCF data file.", "revel_tsv_path"
    )
    min_score: float | None = _min_score_param("REVEL", "0.5")


@dataclass(frozen=True, kw_only=True)
class VcfPhylopParams(_AnnotatorParams):
    """PhyloP conservation scores as ``phylop_annotated.vcf.gz``."""

    COMMAND = "vcf phylop"

    phylop_file: Path | None = _resource_param(
        "Path to a PhyloP bigWig (phylop_<build>.bw), or a TSV/VCF of scores.",
        "phylop_tsv_path",
    )
    min_score: float | None = _min_score_param("PhyloP", "2.0")


@dataclass(frozen=True, kw_only=True)
class VcfCaddParams(_AnnotatorParams):
    """CADD deleteriousness scores (CADD_RAW, CADD_PHRED) as
    ``cadd_annotated.vcf.gz``."""

    COMMAND = "vcf cadd"

    cadd_file: Path | None = _resource_param(
        "Path to the CADD whole-genome SNV TSV (cadd_<build>.tsv.gz).",
        "cadd_tsv_path",
    )
    cadd_indel_file: Path | None = _resource_param(
        "Path to a CADD indel TSV (cadd_indel_<build>.tsv.gz); used when present.",
        "cadd_indel_tsv_path",
    )
    min_score: float | None = _min_score_param("CADD PHRED", "20")


@dataclass(frozen=True, kw_only=True)
class VcfGerpParams(_AnnotatorParams):
    """GERP++ conservation scores as ``gerp_annotated.vcf.gz``."""

    COMMAND = "vcf gerp"

    gerp_file: Path | None = _resource_param(
        "Path to a GERP++ RS bigWig (gerp_<build>.bw).", "gerp_bigwig_path"
    )
    min_score: float | None = _min_score_param("GERP", "2.0")


@dataclass(frozen=True, kw_only=True)
class VcfGnomadParams(_AnnotatorParams):
    """gnomAD allele frequencies, available ancestry-group maximum FAF95 and homozygote counts as
    ``gnomad_annotated.vcf.gz``."""

    COMMAND = "vcf gnomad"

    gnomad_file: Path | None = _resource_param(
        "Path to gnomAD data: a sites VCF, or the allele-frequency table "
        "from 'ref gnomad --release 4.1 --download'.",
        "gnomad_vcf_path",
    )
    max_af: float | None = param(
        None,
        help="Maximum Allele Frequency to filter for (e.g., 0.01 for 1%%).",
        doc="Also write the calls rarer than this gnomAD allele frequency "
        "(or absent from gnomAD), with confidence labels.",
    )
    sample: str | None = param(None, help="VCF sample for --max-af outputs.")
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.sample is not None and self.max_af is None:
            raise UsageError("--sample requires --max-af.")
        check_confidence(self)


@dataclass(frozen=True, kw_only=True)
class VcfSvFreqParams(_AnnotatorParams):
    """Population frequencies of structural variants (SV_AF, SV_POPMAX_AF,
    SV_FREQ, SV_COMMON, ...) from gnomAD-SV and gnomAD-LR as
    ``sv_freq_annotated.vcf.gz``, and one row per SV in ``sv_freq.tsv``.

    For the SV calls of ``vcf sv`` (Delly, Sniffles, pbsv) and ``vcf cnv``,
    or any VCF of SVs. A call matches a gnomAD SV of the same type by
    reciprocal overlap (deletions, duplications, inversions) or by
    breakpoint distance and size similarity (insertions). Nondirectional
    CNV carrier frequencies and cross-type INS/DUP matches are excluded."""

    COMMAND = "vcf sv-freq"

    sample: str | None = param(None, help="VCF sample for the genotype table.")
    gnomad_sv_file: Path | None = _resource_param(
        "gnomAD-SV table (default: the library's, from 'ref gnomad-sv').",
        "gnomad_sv_path",
    )
    gnomad_lr_file: Path | None = _resource_param(
        "gnomAD-LR table (default: the library's; GRCh38).",
        "gnomad_lr_sv_path",
    )
    min_overlap: float = param(
        0.5,
        help="Minimum reciprocal overlap for same-type DEL/DUP/INV (default 0.5).",
    )
    max_distance: int = param(
        500,
        help="Maximum insertion breakpoint distance, bp (default 500).",
    )
    min_size_similarity: float = param(
        0.5,
        help="Minimum insertion size similarity (default 0.5).",
    )
    common_af: float = param(
        0.01,
        help="AF from which an SV is common (default 0.01).",
    )
    rare_af: float = param(
        0.001,
        help="AF below which an SV is rare (default 0.001).",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not 0 < self.min_overlap <= 1:
            raise UsageError("--min-overlap must be above 0 and at most 1.")
        if not 0 <= self.min_size_similarity <= 1:
            raise UsageError("--min-size-similarity must be between 0 and 1.")
        if self.max_distance < 0:
            raise UsageError("--max-distance must be at least 0.")
        if not 0 < self.rare_af <= self.common_af <= 1:
            raise UsageError(
                "--rare-af and --common-af must satisfy 0 < rare <= common <= 1."
            )


@dataclass(frozen=True, kw_only=True)
class VcfSpliceaiParams(_AnnotatorParams):
    """SpliceAI splicing scores as ``spliceai_annotated.vcf.gz``."""

    COMMAND = "vcf spliceai"

    spliceai_file: Path | None = _resource_param(
        "Path to SpliceAI VCF data file.", "spliceai_vcf_path"
    )


@dataclass(frozen=True, kw_only=True)
class VcfAcmgParams(_AnnotatorParams):
    """Research-only ACMG/AMP classes from fastVEP for a ``vep run`` (vep-rs)
    VCF, as ``acmg_annotated.vcf.gz`` (INFO ACMG_CLASS, ACMG_CRITERIA,
    ACMG_TRANSCRIPT) and ``acmg_summary.json``. Not a diagnosis. Refused
    unless ``research_acmg`` is set; GRCh38 only."""

    COMMAND = "vcf acmg"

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
            try:
                gff3 = acmg_data.recorded_gff3(sa_dir)
            except WGSExtractError:
                gff3 = None  # the run reports the unreadable manifest
            if gff3 is not None:
                yield "gff3", gff3

    def _site_data_paths(self) -> tuple[Path | None, Path | None]:
        """With gnomAD and SpliceAI read per run: the databases folder's
        sites/ cache, which the run writes, and the library's SpliceAI VCF,
        which it reads."""
        from wgsextract_cli.api._params import with_config_defaults
        from wgsextract_cli.core import acmg_data
        from wgsextract_cli.core.reference_resolver import library_roots

        if self.site_data != "per-run":
            return None, None
        filled = with_config_defaults(self)
        root = library_roots(filled.ref).root
        sa_dir = acmg_data.acmg_sa_dir(root, filled.sa_dir)
        chosen = (
            acmg_data.load_manifest(sa_dir).get("spliceai_file") if sa_dir else None
        )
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
class VcfAlphamissenseParams(_AnnotatorParams):
    """AlphaMissense pathogenicity scores as ``alphamissense_annotated.vcf.gz``."""

    COMMAND = "vcf alphamissense"

    am_file: Path | None = _resource_param(
        "Path to AlphaMissense VCF data file.", "alphamissense_vcf_path"
    )
    min_score: float | None = _min_score_param("AlphaMissense", "0.5")


@dataclass(frozen=True, kw_only=True)
class VcfGtexParams(_VcfFileParams):
    """Write exact-ALT GTEx v10 matches to ``gtex_eqtl.tsv`` (SuSiE) or
    ``gtex_eqtl_pairs.tsv`` (significant pairs for a selected tissue)."""

    COMMAND = "vcf gtex"

    ref: Path | None = ref_param()
    pairs: str | None = gtex_pairs_param()

    def __post_init__(self) -> None:
        from wgsextract_cli.core.gtex_pairs import validate_tissue

        super().__post_init__()
        validate_tissue(self.pairs)

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core import gtex_data

        filled = with_config_defaults(self, only={"ref"})
        yield from gtex_data.guarded_paths(filled.ref, filled.pairs)


@dataclass(frozen=True, kw_only=True)
class VcfRegulatoryParams(_AnnotatorParams):
    """Research-only SCREEN cCRE overlap per ALT in ``regulatory_annotated.vcf.gz``."""

    COMMAND = "vcf regulatory"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core import regulatory_data

        filled = with_config_defaults(self, only={"ref"})
        yield from regulatory_data.guarded_paths(filled.ref)


@dataclass(frozen=True, kw_only=True)
class VcfPharmgkbParams(_AnnotatorParams):
    """PharmGKB drug-response annotations as ``pharmgkb_annotated.vcf.gz``
    (GRCh38 only)."""

    COMMAND = "vcf pharmgkb"

    pharmgkb_file: Path | None = _resource_param(
        "Path to PharmGKB VCF or data file.", "pharmgkb_vcf_path"
    )


@dataclass(frozen=True, kw_only=True)
class VcfPharmcatParams(_VcfFileParams, DownloadParams):
    """Star-allele diplotypes and drug-response phenotypes from a GRCh38 VCF
    with PharmCAT: ``<stem>.report.html``, ``.report.json`` and
    ``.phenotype.json``. Missing PharmCAT reference FASTA needs ``download``;
    no sample data is sent to its public reference publisher."""

    COMMAND = "vcf pharmcat"

    sample: str | None = param(None, help="VCF sample name.")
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
        "`typing cyp2d6` or `typing hla`. Repeatable; one call per gene.",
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
class VcfChainAnnotateParams(_VcfFileParams):
    """Several annotations applied in turn, as ``chain_annotated.vcf.gz``;
    steps whose tool or data is missing are skipped with a warning, except
    explicitly requested SCREEN or GTEx tracks. Set ``continue_on_error``
    to skip unavailable or failed annotation tracks. A step journal supports resuming."""

    COMMAND = "vcf chain-annotate"

    ref: Path | None = ref_param()
    threads: int | None = threads_param()
    annotations: str = param(
        "clinvar,revel,phylop,gnomad,vep",
        help="Distinct comma-separated annotations (default: clinvar,revel,phylop,gnomad,vep). "
        "Include gtex to write a separate TSV for the final variants.",
    )
    pairs: str | None = gtex_pairs_param()
    continue_on_error: bool = param(
        False,
        help="Warn and skip unavailable or failed annotations.",
        action="store_true",
    )
    keep_intermediates: bool = param(
        False,
        help="Keep intermediate VCFs after success so later runs can reuse them.",
        action="store_true",
    )
    region: str | None = _region_param(
        "Only annotate this region (e.g. chr22:1000-2000) or comma-separated regions."
    )
    bed: Path | None = param(
        None,
        help="Only annotate regions in this 0-based BED or BED.gz file; clip to known contig lengths.",
        path="file",
    )
    restart: bool = restart_param(aliases=("--restart",))
    force_steps: tuple[str, ...] | None = force_steps_param(
        (
            "select", "clinvar", "revel", "phylop", "cadd", "gerp", "gnomad",
            "spliceai", "alphamissense", "pharmgkb", "regulatory", "vep", "trim", "gtex",
        ),
        aliases=("--force-steps",),
    )  # fmt: skip
    dry_run: bool = dry_run_param()
    to_table: bool = param(
        False,
        help="Also export a variant table and SQLite database.",
        action="store_true",
    )
    sample: str | None = param(None, help="VCF sample for --to-table.")
    table_format: str | None = param(
        None, help="Format with --to-table (default: tsv).", choices=("tsv", "parquet")
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        names = {ann.strip().lower() for ann in self.annotations.split(",")}
        if "regulatory" in names:
            from wgsextract_cli.core import regulatory_data

            filled = with_config_defaults(self, only={"ref"})
            yield from regulatory_data.guarded_paths(filled.ref)
        if "gtex" in names:
            from wgsextract_cli.core import gtex_data

            filled = with_config_defaults(self, only={"ref"})
            yield from gtex_data.guarded_paths(filled.ref, filled.pairs)

    def __post_init__(self) -> None:
        from wgsextract_cli.core.gtex_pairs import validate_tissue

        super().__post_init__()
        if self.region is not None and self.bed is not None:
            raise UsageError("--region and --bed cannot be used together.")
        if self.table_format is not None and not self.to_table:
            raise UsageError("--table-format requires --to-table.")
        if self.sample is not None and not self.to_table:
            raise UsageError("--sample requires --to-table.")
        validate_tissue(self.pairs)
        if self.pairs is not None and "gtex" not in {
            ann.strip().lower() for ann in self.annotations.split(",")
        }:
            raise UsageError("--pairs requires gtex in --annotations.")
