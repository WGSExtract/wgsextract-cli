"""Annotation task parameter declarations and their field helpers."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import Params, param, with_config_defaults
from wgsextract_cli.api._shared import (
    check_confidence,
    confidence_depth_param,
    confidence_gq_param,
    dry_run_param,
    force_steps_param,
    gtex_pairs_param,
    outdir_param,
    ref_param,
    restart_param,
    threads_param,
)
from wgsextract_cli.api._vep_shared import engine_param
from wgsextract_cli.api.vcf_specs.shared import (
    _AnnotatorParams,
    _min_score_param,
    _region_param,
    _resource_param,
    _vcf_input_param,
    _VcfFileParams,
)
from wgsextract_cli.core.messages import CLI_HELP as SHARED_CLI_HELP
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.vep_engines import ASSEMBLIES

# Tracks that fail `annotate chain` when missing unless --continue-on-error
# is set; ordinary annotation tracks are skipped without --continue-on-error.
MANDATORY_CHAIN_TRACKS: frozenset[str] = frozenset({"regulatory", "gtex"})


@dataclass(frozen=True, kw_only=True)
class AnnotateClinvarParams(_AnnotatorParams):
    """ClinVar significance and disease (CLNSIG, CLNDN) as
    ``clinvar_annotated.vcf.gz``; the pathogenic and likely pathogenic calls,
    with sequencing confidence labels, as ``clinvar_pathogenic.vcf.gz``.
    Matching requires an indexed reference FASTA (``ref``, else the library).
    Both copies are reference-normalized; phase-supported SNVs can match MNVs.
    Review status, stars and ClinVar identity remain separate from sequencing
    confidence. Conflicting assertions go to ``clinvar_conflicts.vcf.gz`` and
    their own confidence table, not the consensus pathogenic subset."""

    COMMAND = "annotate clinvar"

    clinvar_file: Path | None = _resource_param(
        "Path to ClinVar VCF data file.", "clinvar_vcf_path"
    )
    sample: str | None = param(
        None, help="VCF sample for confidence outputs.", sample_role="input_selector"
    )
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
class AnnotateRevelParams(_AnnotatorParams):
    """REVEL missense pathogenicity scores as ``revel_annotated.vcf.gz``."""

    COMMAND = "annotate revel"

    revel_file: Path | None = _resource_param(
        "Path to REVEL TSV or VCF data file.", "revel_tsv_path"
    )
    min_score: float | None = _min_score_param("REVEL", "0.5")


@dataclass(frozen=True, kw_only=True)
class AnnotatePhylopParams(_AnnotatorParams):
    """PhyloP conservation scores as ``phylop_annotated.vcf.gz``."""

    COMMAND = "annotate phylop"

    phylop_file: Path | None = _resource_param(
        "Path to a PhyloP bigWig (phylop_<build>.bw), or a TSV/VCF of scores.",
        "phylop_tsv_path",
    )
    min_score: float | None = _min_score_param("PhyloP", "2.0")


@dataclass(frozen=True, kw_only=True)
class AnnotateCaddParams(_AnnotatorParams):
    """CADD deleteriousness scores (CADD_RAW, CADD_PHRED) as
    ``cadd_annotated.vcf.gz``."""

    COMMAND = "annotate cadd"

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
class AnnotateGerpParams(_AnnotatorParams):
    """GERP++ conservation scores as ``gerp_annotated.vcf.gz``."""

    COMMAND = "annotate gerp"

    gerp_file: Path | None = _resource_param(
        "Path to a GERP++ RS bigWig (gerp_<build>.bw).", "gerp_bigwig_path"
    )
    min_score: float | None = _min_score_param("GERP", "2.0")


@dataclass(frozen=True, kw_only=True)
class AnnotateGnomadParams(_AnnotatorParams):
    """gnomAD allele frequencies, available ancestry-group maximum FAF95 and homozygote counts as
    ``gnomad_annotated.vcf.gz``."""

    COMMAND = "annotate gnomad"

    gnomad_file: Path | None = _resource_param(
        "Path to gnomAD data: a sites VCF, or the allele-frequency table "
        "from 'data get gnomad --release 4.1'.",
        "gnomad_vcf_path",
    )
    max_af: float | None = param(
        None,
        help="Maximum Allele Frequency to filter for (e.g., 0.01 for 1%%).",
        doc="Also write the calls rarer than this gnomAD allele frequency "
        "(or absent from gnomAD), with confidence labels.",
    )
    sample: str | None = param(
        None, help="VCF sample for --max-af outputs.", sample_role="input_selector"
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.sample is not None and self.max_af is None:
            raise UsageError("--sample requires --max-af.")
        check_confidence(self)


@dataclass(frozen=True, kw_only=True)
class AnnotateGnomadSvParams(_AnnotatorParams):
    """Population frequencies of structural variants (SV_AF, SV_POPMAX_AF,
    SV_FREQ, SV_COMMON, ...) from gnomAD-SV and gnomAD-LR as
    ``sv_freq_annotated.vcf.gz``, and one row per SV in ``sv_freq.tsv``.

    For the SV calls of ``call sv`` (Delly, Sniffles, pbsv) and ``call cnv``,
    or any VCF of SVs. A call matches a gnomAD SV of the same type by
    reciprocal overlap (deletions, duplications, inversions) or by
    breakpoint distance and size similarity (insertions). Nondirectional
    CNV carrier frequencies and cross-type INS/DUP matches are excluded."""

    COMMAND = "annotate gnomad-sv"

    sample: str | None = param(
        None, help="VCF sample for the genotype table.", sample_role="input_selector"
    )
    gnomad_sv_file: Path | None = _resource_param(
        "gnomAD-SV table (default: the library's, from 'data get gnomad-sv').",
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
class AnnotateSpliceaiParams(_AnnotatorParams):
    """SpliceAI splicing scores as ``spliceai_annotated.vcf.gz``."""

    COMMAND = "annotate spliceai"

    spliceai_file: Path | None = _resource_param(
        "Path to SpliceAI VCF data file.", "spliceai_vcf_path"
    )


@dataclass(frozen=True, kw_only=True)
class AnnotateAlphamissenseParams(_AnnotatorParams):
    """AlphaMissense pathogenicity scores as ``alphamissense_annotated.vcf.gz``."""

    COMMAND = "annotate alphamissense"

    am_file: Path | None = _resource_param(
        "Path to AlphaMissense VCF data file.", "alphamissense_vcf_path"
    )
    min_score: float | None = _min_score_param("AlphaMissense", "0.5")


@dataclass(frozen=True, kw_only=True)
class AnnotateGtexParams(_VcfFileParams):
    """Write exact-ALT GTEx v10 matches to ``gtex_eqtl.tsv`` (SuSiE) or
    ``gtex_eqtl_pairs.tsv`` (significant pairs for a selected tissue)."""

    COMMAND = "annotate gtex"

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
class AnnotateRegulatoryParams(_AnnotatorParams):
    """Research-only SCREEN cCRE overlap per ALT in ``regulatory_annotated.vcf.gz``."""

    COMMAND = "annotate regulatory"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core import regulatory_data

        filled = with_config_defaults(self, only={"ref"})
        yield from regulatory_data.guarded_paths(filled.ref)


@dataclass(frozen=True, kw_only=True)
class AnnotatePharmgkbParams(_AnnotatorParams):
    """PharmGKB drug-response annotations as ``pharmgkb_annotated.vcf.gz``
    (GRCh38 only)."""

    COMMAND = "annotate pharmgkb"

    pharmgkb_file: Path | None = _resource_param(
        "Path to PharmGKB VCF or data file.", "pharmgkb_vcf_path"
    )


@dataclass(frozen=True, kw_only=True)
class AnnotateChainParams(_VcfFileParams):
    """Apply tracks in order to ``chain_annotated.vcf.gz``. A journal supports
    resuming. Missing tracks warn except SCREEN and GTEx, which fail by default.
    Set ``continue_on_error`` to warn and skip missing or failed tracks."""

    COMMAND = "annotate chain"

    ref: Path | None = ref_param()
    threads: int | None = threads_param()
    annotations: str = param(
        "clinvar,revel,phylop,gnomad,vep",
        help="Distinct comma-separated tracks; gtex writes a separate TSV.",
    )
    pairs: str | None = gtex_pairs_param()
    continue_on_error: bool = param(
        False,
        help="Warn and skip failed or missing tracks.",
        action="store_true",
    )
    keep_intermediates: bool = param(
        False,
        help="Keep intermediate VCFs for reuse after success.",
        action="store_true",
    )
    region: str | None = _region_param(
        "Comma-separated regions (e.g. chr22:1000-2000)."
    )
    bed: Path | None = param(
        None,
        help="0-based BED or BED.gz regions, clipped to known contig lengths.",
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
    sample: str | None = param(
        None, help="VCF sample for --to-table.", sample_role="input_selector"
    )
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


@dataclass(frozen=True, kw_only=True)
class AnnotateVepParams(Params):
    """Annotate variants with VEP (see the module docstring)."""

    COMMAND = "annotate vep"

    input: Path = param(
        doc="VCF, BCF, BAM or CRAM to annotate, or a folder: every such file "
        "in it except earlier VEP outputs.",
        flags=("--input", "-i"),
        path="file_or_directory",
        shared=True,
        required_message=LOG_MESSAGES["input_required"],
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    engine: str | None = engine_param()
    vep_cache: Path | None = param(
        None,
        help="Path to VEP cache directory (e.g., $HOME/.vep)",
        doc="VEP cache folder (default: vep_cache_directory, library vep/, or ~/.vep).",
        path="directory",
        config_key="vep_cache_directory",
    )
    vep_assembly: str | None = param(
        None,
        help="Reference assembly for VEP (GRCh37, GRCh38 or T2T-CHM13v2.0)",
        doc="Assembly VEP annotates against. For BAM or CRAM input, the "
        "alignment header, FASTA and explicit assembly must agree where known. "
        "T2T-CHM13v2.0 needs vep-rs.",
        flags=("--assembly",),
        hidden_flags=("--vep-assembly",),
        choices=ASSEMBLIES,
    )
    vep_cache_version: str = param("116", help="VEP cache version (default: 116)")
    vcf_type: str = param(
        "auto",
        help="Type of variants (affects VEP args)",
        doc="Variant type: 'sv' and 'cnv' add VEP's structural-variant options; "
        "'auto' detects it from the input.",
        choices=("auto", "snp-indel", "sv", "cnv"),
    )
    add_chr: bool = param(
        False,
        help="Add 'chr' prefix to chromosomes",
        doc="Give VEP the input with a 'chr' prefix on chromosome names.",
        action="store_true",
    )
    force: bool = param(
        False, help="Force re-run even if output exists", action="store_true"
    )
    preset: str = param(
        "everything",
        help="What VEP annotates: 'everything' (default), or 'fast' (about twice as "
        "fast: consequences, genes, MANE transcripts, SIFT and PolyPhen; no "
        "population frequencies, for which use 'annotate gnomad', and no HGVS)",
        choices=("everything", "fast"),
    )
    vep_args: str | None = param(
        None,
        help="Additional raw arguments to pass to VEP (e.g., '--everything --pick')",
        doc="Additional raw arguments to pass to VEP. For BAM or CRAM, choose "
        "the assembly and FASTA with --assembly and --ref instead.",
        local_only=True,
    )
    format: str = param(
        "vcf", help="Output format (default: vcf)", choices=("vcf", "tab", "json")
    )
    ploidy_file: Path | None = param(
        None,
        help="File defining ploidy per chromosome (auto-resolved if possible)",
        doc="Ploidy file for calling a BAM or CRAM (default: the reference "
        "library's); wins over ploidy.",
        path="file",
    )
    ploidy: str | None = param(
        None,
        help="Predefined ploidy name or value (e.g., 'human')",
        doc="bcftools ploidy name or value for calling a BAM or CRAM "
        "(default: the preset for a confirmed GRCh37 or GRCh38 build). "
        "Unknown builds and T2T need this or a ploidy file.",
    )
    region: str | None = param(
        None,
        help="Chromosomal region (e.g. chrM, chrY:10000-20000)",
        flags=("-r", "--region"),
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not re.fullmatch(r"[0-9]+", self.vep_cache_version):
            raise UsageError(f"Invalid --vep-cache-version {self.vep_cache_version!r}.")

    def write_folders(self) -> Iterator[Path]:
        # An unindexed .vcf.gz input is indexed beside itself.
        path = self.input.expanduser()
        yield path if path.is_dir() else path.parent


@dataclass(frozen=True, kw_only=True)
class AnnotateCustomParams(_VcfFileParams):
    """Copy columns from an annotation VCF or tab file into ``annotated.vcf.gz``."""

    COMMAND = "annotate custom"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()
    ann_vcf: Path | None = param(
        None,
        help="Annotation VCF file (auto-resolved from --ref if possible)",
        path="file",
    )
    cols: str | None = param(
        None,
        help="Columns to annotate (e.g. ID,INFO/HG)",
        doc="bcftools annotate -c columns; default: inferred from the "
        "annotation file's header.",
    )
