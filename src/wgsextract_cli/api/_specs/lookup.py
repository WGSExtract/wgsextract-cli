"""Parameter declarations for the lookup API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import (
    confidence_depth_param,
    confidence_gq_param,
    input_param,
    optional_input_param,
    outdir_param,
    ref_param,
)

_BUILDS = ("GRCh37", "GRCh38", "CHM13v2.0")
GENE_EXPORTS = ("all", "rare-damaging", "clinvar-plp", "acmg-plp")


@dataclass(frozen=True, kw_only=True)
class LookupVariantParams(Params):
    """Look up one sample's genotype and evidence state at an rsID, a
    build-qualified locus or a gene, with what its personal report says
    there. Local files only; writes nothing."""

    COMMAND = "lookup variant"

    input: Path = input_param(
        "The sample's VCF/BCF: variants-only or a gVCF. Its gVCF (from --gvcf, "
        "or its run's manifest) tells confident reference from not assessed."
    )
    rsid: str | None = param(
        None,
        help="dbSNP rsID, e.g. rs429358 (merged IDs follow dbSNP build 157).",
        exclusive="query",
        metavar="RSID",
    )
    gene: str | None = param(
        None,
        help="Gene symbol or alias (NCBI RefSeq), e.g. APOE: its calls and "
        "evidence, paged by --limit.",
        exclusive="query",
        metavar="GENE",
    )
    locus: str | None = param(
        None,
        help="BUILD:CHROM:POS[-END][:REF>ALT], e.g. GRCh38:chr19:44908684:T>C; "
        "with --rsid or --gene, chooses one of several placements.",
        metavar="LOCUS",
    )
    sample: str | None = param(
        None,
        help="Sample of a multi-sample VCF (required for one).",
        sample_role="input_selector",
    )
    gvcf: Path | None = param(
        None,
        help="The sample's gVCF, if not the input or recorded by its run.",
        path="file",
    )
    report: Path | None = param(
        None,
        help="Personal report JSON (or its folder) to join (default: the one "
        "in the input's folder).",
        path="file_or_directory",
    )
    build: str | None = param(
        None,
        help="The input's build when its header doesn't show it.",
        choices=_BUILDS,
    )
    ref: Path | None = ref_param()
    limit: int = param(
        50, help="Calls per page of a gene or region (1-1000; default 50).", minimum=1
    )
    cursor: str | None = param(
        None, help="next_cursor of the previous page.", metavar="CURSOR"
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (self.rsid or self.gene or self.locus):
            raise UsageError("Give --rsid, --locus or --gene.")
        if self.rsid and self.gene:
            raise UsageError("Give --rsid or --gene, not both.")


@dataclass(frozen=True, kw_only=True)
class LookupGeneParams(Params):
    """One gene from local data: its span and transcripts, the sample's
    variants in it with their annotations, and read depth over its exons.
    ``details`` holds the ``wgsextract.gene/1`` document; nothing is fetched.
    """

    COMMAND = "lookup gene"

    gene: str = param(
        help="Gene symbol or alias (RefSeq, e.g. BRCA1), from the bundled "
        "NCBI RefSeq annotations.",
        flags=("--gene",),
        metavar="SYMBOL",
        required_message="--gene is required.",
    )
    input: Path | None = optional_input_param(
        "BAM or CRAM whose read depth over the gene's exons to report."
    )
    vcf_input: Path | None = param(
        None,
        help="The sample's VCF (annotated with annotate vep, annotate clinvar, annotate gnomad "
        "and health acmg for those columns) whose variants in the gene to list.",
        flags=("--vcf-input",),
        path="file",
    )
    ref: Path | None = ref_param(local_only=True)
    outdir: Path | None = outdir_param()
    build: str | None = param(
        None,
        help="Build of the gene annotations when no input gives one (default: hg38).",
        choices=("hg38", "hg19", "t2t"),
    )
    sample: str | None = param(
        None,
        help="VCF sample whose genotypes to use (default: the first).",
        sample_role="input_selector",
    )
    min_depth: float | None = param(
        None,
        help="Depth an exon base needs to count as callable (default: config "
        "confidence_min_depth; halved on haploid loci).",
        flags=("--min-depth",),
        metavar="N",
        minimum=0,
    )
    export: str | None = param(
        None,
        help="Also write the gene's variant rows, all or one page filter's, "
        "as <vcf stem>_<gene>_<filter>_variants.tsv.",
        choices=GENE_EXPORTS,
        writes=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.export and self.vcf_input is None:
            raise UsageError("--export needs --vcf-input.")
