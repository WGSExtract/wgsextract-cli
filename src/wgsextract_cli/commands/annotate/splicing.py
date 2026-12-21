import logging
from pathlib import Path

from wgsextract_cli.api._specs.annotate import (
    AnnotateAlphamissenseParams,
    AnnotatePharmgkbParams,
    AnnotateSpliceaiParams,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    annotate_vcf,
    annotation_context,
    prepare_tabix_annotation,
    record_annotated,
    require_annotation_file,
    resource,
    run_min_score_filter,
)
from wgsextract_cli.commands.vcf.inputs import vcf_input_handler
from wgsextract_cli.core.alignment.metadata import get_vcf_build
from wgsextract_cli.core.builds import is_hg38_build
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.pharmgkb import INFO_HEADER as PHARMGKB_INFO_HEADER
from wgsextract_cli.core.pharmgkb import table_provenance
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import ensure_vcf_prepared, is_vcf_path
from wgsextract_cli.core.variant_scores import SPLICEAI_MATCH
from wgsextract_cli.policy import require_allowed_use

SPLICEAI_ANNOTATED = "spliceai_annotated.vcf.gz"
ALPHAMISSENSE_ANNOTATED = "alphamissense_annotated.vcf.gz"
PHARMGKB_ANNOTATED = "pharmgkb_annotated.vcf.gz"


def run_spliceai(params: AnnotateSpliceaiParams) -> None:
    require_allowed_use("spliceai", label="SpliceAI")
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file, outdir, lib = annotation_context(params, SPLICEAI_ANNOTATED)
    logging.info(f"Annotating VCF with SpliceAI scores: {input_file}")

    spliceai_file = require_annotation_file(
        resource(params, "spliceai_file", lib.spliceai_vcf),
        "vcf_spliceai_missing",
        "spliceai",
    )
    ann_out = str(Path(outdir, SPLICEAI_ANNOTATED))
    annotate_vcf(
        ensure_vcf_prepared(input_file),
        ensure_vcf_prepared(spliceai_file),
        "INFO/SpliceAI",
        ann_out,
        outdir,
        "SpliceAI",
        threads=params.threads,
        reference=lib.fasta,
        annotation_source=spliceai_file,
        mark_matches=SPLICEAI_MATCH,
    )
    record_annotated(ann_out)
    logging.info(LOG_MESSAGES["vcf_spliceai_done"].format(output=ann_out))


def run_alphamissense(params: AnnotateAlphamissenseParams) -> None:
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file, outdir, lib = annotation_context(params, ALPHAMISSENSE_ANNOTATED)
    logging.info(f"Annotating VCF with AlphaMissense scores: {input_file}")

    am_file = require_annotation_file(
        resource(params, "am_file", lib.alphamissense_vcf),
        "vcf_alphamissense_missing",
        "alphamissense",
    )
    am_vcf = prepare_tabix_annotation(am_file, "AlphaMissense")
    ann_out = str(Path(outdir, ALPHAMISSENSE_ANNOTATED))
    if is_vcf_path(am_vcf, bcf=False):
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            am_vcf,
            "INFO/am_pathogenicity,INFO/am_class",
            ann_out,
            outdir,
            "AlphaMissense",
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=am_file,
        )
    else:
        # TSV: CHROM POS REF ALT genome uniprot_id transcript_id protein_variant
        #      am_pathogenicity am_class
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            am_vcf,
            "CHROM,POS,REF,ALT,-,-,-,-,INFO/am_pathogenicity,INFO/am_class",
            ann_out,
            outdir,
            "AlphaMissense",
            [
                "##INFO=<ID=am_pathogenicity,Number=1,Type=Float,"
                'Description="AlphaMissense pathogenicity score">',
                "##INFO=<ID=am_class,Number=1,Type=String,"
                'Description="AlphaMissense classification">',
            ],
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=am_file,
        )

    run_min_score_filter(
        ann_out,
        outdir,
        params.min_score,
        "am_pathogenicity",
        "alphamissense",
        "AlphaMissense",
        "vcf_alphamissense_done",
    )


def run_pharmgkb(params: AnnotatePharmgkbParams) -> None:
    require_allowed_use("pharmgkb", label="PharmGKB")
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file, outdir, lib = annotation_context(params, PHARMGKB_ANNOTATED)
    logging.info(f"Annotating VCF with PharmGKB data: {input_file}")

    pharmgkb_file = resource(params, "pharmgkb_file", lib.pharmgkb_vcf)
    # Without a library, the build comes from the VCF's own header.
    build = lib.build or get_vcf_build(input_file)
    if not pharmgkb_file and build and not is_hg38_build(build):
        # `data get pharmgkb` builds GRCh38 positions only; running it won't help.
        raise WGSExtractError(
            LOG_MESSAGES["vcf_pharmgkb_grch38_only"].format(build=build)
        )
    pharmgkb_file = require_annotation_file(
        pharmgkb_file, "vcf_pharmgkb_missing", "pharmgkb"
    )
    ann_out = str(Path(outdir, PHARMGKB_ANNOTATED))
    if is_vcf_path(pharmgkb_file, bcf=False):
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            ensure_vcf_prepared(pharmgkb_file),
            "INFO/PHARMGKB",
            ann_out,
            outdir,
            "PharmGKB",
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=pharmgkb_file,
        )
    else:
        # The table `data get pharmgkb` builds: #CHROM, POS, REF, ALT, PHARMGKB.
        table = prepare_tabix_annotation(pharmgkb_file, "PharmGKB")
        source = table_provenance(table)
        if source:
            result = current_result()
            result.set_details({**(result.details or {}), "pharmgkb_source": source})
        if not (source.get("license") and source.get("retrieved")):
            warn(
                "pharmgkb_provenance_missing",
                f"{pharmgkb_file} records no ClinPGx licence or retrieval date; "
                "rebuild it with 'wgsextract data get pharmgkb' to keep them.",
            )
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            table,
            "CHROM,POS,REF,ALT,INFO/PHARMGKB",
            ann_out,
            outdir,
            "PharmGKB",
            [
                PHARMGKB_INFO_HEADER,
                *(f"##PHARMGKB_{key}={value}" for key, value in source.items()),
            ],
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=pharmgkb_file,
        )
    record_annotated(ann_out)
    logging.info(f"PharmGKB annotation complete: {ann_out}")


cmd_spliceai = vcf_input_handler(AnnotateSpliceaiParams, run_spliceai)
cmd_alphamissense = vcf_input_handler(AnnotateAlphamissenseParams, run_alphamissense)
cmd_pharmgkb = vcf_input_handler(AnnotatePharmgkbParams, run_pharmgkb)
