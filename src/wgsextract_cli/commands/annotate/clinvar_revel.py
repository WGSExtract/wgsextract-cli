import logging
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path

from wgsextract_cli.api._specs.annotate import (
    AnnotateClinvarParams,
    AnnotateRevelParams,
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
from wgsextract_cli.core import clinical_evidence as ce
from wgsextract_cli.core import variant_confidence
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import ensure_vcf_prepared, is_vcf_path
from wgsextract_cli.policy import require_allowed_use

CLINVAR_ANNOTATED = "clinvar_annotated.vcf.gz"
CLINVAR_PATHOGENIC = "clinvar_pathogenic.vcf.gz"
# GENEINFO (SYMBOL:GeneID|...) names the genes ClinVar placed the variant in.
CLINVAR_COLUMNS = (
    "CLNSIG",
    "CLNDN",
    "GENEINFO",
    "CLNREVSTAT",
    "CLNSIGCONF",
    "CLNVC",
    ce.IDENTITY,
    ce.STARS,
    ce.TIER,
)
# The record each call was split from, so a report knows that two ALTs of one
# 1/2 call are on opposite copies.
CLINVAR_TABLE_COLUMNS = (
    *CLINVAR_COLUMNS,
    variant_confidence.SPLIT_TAG,
    ce.ORIGIN,
    ce.COMPONENTS,
)
REVEL_ANNOTATED = "revel_annotated.vcf.gz"


def run_clinvar(params: AnnotateClinvarParams) -> None:
    from wgsextract_cli.core.results import current_result

    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file, outdir, lib = annotation_context(
        params, CLINVAR_ANNOTATED if params.annotation_only else CLINVAR_PATHOGENIC
    )
    sample = params.sample
    multisample = False
    if not params.annotation_only:
        from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

        names = list_samples(input_file)
        multisample = len(names) > 1
        index = vcf_sample_index(names, sample, path=input_file, allow_sites_only=True)
        sample = names[index] if index is not None else None
    logging.info(LOG_MESSAGES["vcf_clinvar_start"].format(input=input_file))

    clinvar_vcf = require_annotation_file(
        resource(params, "clinvar_file", lib.clinvar_vcf),
        "vcf_clinvar_missing",
        "clinvar",
    )
    logging.info(LOG_MESSAGES["vcf_clinvar_resolve"].format(path=clinvar_vcf))
    if not lib.fasta:
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "ClinVar matching",
            input_path=input_file,
            ref=params.ref,
        )

    # Transfer CLNSIG (significance), CLNDN (disease name) and, when the
    # ClinVar file has it, GENEINFO. The input's own GENEINFO is dropped, so
    # any left names ClinVar's genes.
    clinvar_source = clinvar_vcf
    clinvar_vcf = ensure_vcf_prepared(clinvar_source)
    input_vcf = ensure_vcf_prepared(input_file)
    header = _vcf_header(clinvar_vcf)
    annotate_columns = (*CLINVAR_COLUMNS, ce.GERMLINE)
    columns = [
        c
        for c in annotate_columns
        if f"##INFO=<ID={c}," in header
        or c in (ce.IDENTITY, ce.STARS, ce.TIER, ce.GERMLINE)
    ]
    ann_out = str(Path(outdir, CLINVAR_ANNOTATED))
    reference = lib.fasta

    def annotate(source: str, dest: str, work: str) -> str:
        return annotate_vcf(
            source,
            clinvar_vcf,
            ",".join(columns),
            dest,
            work,
            "ClinVar",
            threads=params.threads,
            reference=reference,
            annotation_source=clinvar_source,
            compose_mnvs=True,
            compose_thresholds=variant_confidence.thresholds_from(params),
            remove=tuple(f"INFO/{c}" for c in annotate_columns),
        )

    normalized_clinvar = annotate(input_vcf, ann_out, outdir)
    if params.annotation_only:
        record_annotated(ann_out)
        current_result().add_metrics(annotation_only=True)
        return
    current_result().add_metrics(vcf_sample=sample, vcf_multisample=multisample)
    if multisample:
        from wgsextract_cli.core.variant_sample import indexed_vcf_copy

        assert sample is not None
        # MNVs are reconstructed from one person's phased calls. Keep the
        # cohort annotation separate from the confidence VCFs.
        with tempfile.TemporaryDirectory(prefix=".wgse_sample_", dir=outdir) as work:
            selected = indexed_vcf_copy(input_vcf, work, sample, clean_cohort_info=True)
            annotated = str(Path(work, CLINVAR_ANNOTATED))
            annotate(selected, annotated, work)
            _confidence_outputs(
                params,
                annotated,
                input_file,
                outdir,
                normalized_clinvar,
                reference,
                columns,
                sample,
            )
    else:
        _confidence_outputs(
            params,
            ann_out,
            input_file,
            outdir,
            normalized_clinvar,
            reference,
            columns,
            sample,
        )
    record_annotated(ann_out)


def _confidence_outputs(
    params: AnnotateClinvarParams,
    ann_out: str,
    input_file: str,
    outdir: str,
    normalized_clinvar: str,
    reference: str,
    columns: list[str],
    sample: str | None,
) -> None:
    path_out = str(Path(outdir, CLINVAR_PATHOGENIC))
    logging.info(LOG_MESSAGES["vcf_clinvar_filtering"].format(output=path_out))
    # Substring match also covers Pathogenic/Likely_pathogenic combinations.
    try:
        include = '(CLNSIG ~ "Pathogenic" || CLNSIG ~ "Likely_pathogenic") && CLNSIG !~ "Conflicting"'
        if "CLNSIGCONF" in columns:
            include += ' && CLNSIGCONF = "."'
        summary = variant_confidence.label_vcf(
            ann_out,
            path_out,
            variant_confidence.thresholds_from(params),
            include=include,
            summary_columns=CLINVAR_TABLE_COLUMNS,
            samples=(input_file,),
            sample=sample,
        )
        with tempfile.TemporaryDirectory(prefix=".wgse_evidence_", dir=outdir) as work:
            variant_confidence.add_reference_evidence(
                summary,
                input_file,
                work,
                clinvar_sites=_read_pathogenic_sites(normalized_clinvar, include),
                reference=reference,
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"ClinVar filtering failed: {e}") from e
    table = str(Path(outdir, "clinvar_pathogenic.confidence.tsv"))
    variant_confidence.write_table(
        table,
        summary,
        CLINVAR_TABLE_COLUMNS,
        "ClinVar pathogenic/likely pathogenic calls",
    )
    variant_confidence.record(
        summary,
        output=path_out,
        role="clinvar_pathogenic",
        what="ClinVar pathogenic/likely pathogenic calls",
        table=table,
        clinical=summary.carried,
    )
    from wgsextract_cli.core.results import current_result

    conflicts = str(Path(outdir, "clinvar_conflicts.vcf.gz"))
    conflict_expr = 'CLNSIG ~ "Conflicting"'
    if "CLNSIGCONF" in columns:
        conflict_expr += ' || CLNSIGCONF != "."'
    conflict_summary = variant_confidence.label_vcf(
        ann_out,
        conflicts,
        variant_confidence.thresholds_from(params),
        include=conflict_expr,
        summary_columns=CLINVAR_TABLE_COLUMNS,
        samples=(input_file,),
        sample=sample,
    )
    conflict_table = str(Path(outdir, "clinvar_conflicts.confidence.tsv"))
    variant_confidence.write_table(
        conflict_table,
        conflict_summary,
        CLINVAR_TABLE_COLUMNS,
        "ClinVar conflicting assertions (not consensus P/LP)",
    )
    result = current_result()
    conflict_metrics = conflict_summary.metrics("clinvar_conflict_confidence")
    result.add_output(conflicts, "clinvar_conflicts", metrics=conflict_metrics)
    result.add_metrics(**conflict_metrics)
    if conflict_summary.carried:
        details = dict(result.details or {})
        previous_confidence = details.get("confidence", [])
        if not isinstance(previous_confidence, Iterable):
            raise TypeError("Result confidence details must be iterable.")
        details["confidence"] = [
            *previous_confidence,
            conflict_summary.details(conflicts, "clinvar_conflicts"),
        ]
        result.set_details(details)
    if conflict_summary.counts[variant_confidence.LOW]:
        from wgsextract_cli.core.results import warn

        warn(
            "low_confidence_conflicts",
            "Some conflicting ClinVar assertions have low sequencing confidence.",
            count=conflict_summary.counts[variant_confidence.LOW],
        )
    current_result().add_output(conflict_table, "clinvar_conflict_table", kind="tsv")
    logging.info(LOG_MESSAGES["vcf_clinvar_done"].format(output=path_out))


def pathogenic_sites(
    clinvar_vcf: str, include: str, reference: str, work: str
) -> Iterator[tuple[str, int, int]]:
    """The ClinVar records ``include`` selects, as (contig, start, end)."""
    from wgsextract_cli.commands.annotate.matching import normalized_clinvar_resource

    yield from _read_pathogenic_sites(
        normalized_clinvar_resource(clinvar_vcf, reference, work), include
    )


def _read_pathogenic_sites(
    clinvar_vcf: str, include: str
) -> Iterator[tuple[str, int, int]]:
    query = ["bcftools", "query", "--allow-undef-tags", "-i", include,
             "-f", "%CHROM\t%POS\t%REF\t%INFO/END\n", clinvar_vcf]  # fmt: skip
    for line in run_command(query, capture_output=True).stdout.splitlines():
        contig, pos, ref, end = line.split("\t")
        yield (
            contig,
            int(pos),
            max(int(pos) + max(len(ref), 1) - 1, int(end) if end.isdigit() else 0),
        )


def _vcf_header(vcf: str) -> str:
    return run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout


def run_revel(params: AnnotateRevelParams) -> None:
    require_allowed_use("revel", label="REVEL")
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file, outdir, lib = annotation_context(params, REVEL_ANNOTATED)
    logging.info(LOG_MESSAGES["vcf_revel_start"].format(input=input_file))

    revel_file = require_annotation_file(
        resource(params, "revel_file", lib.revel_file), "vcf_revel_missing", "revel"
    )
    logging.info(LOG_MESSAGES["vcf_revel_resolve"].format(path=revel_file))

    revel_vcf = prepare_tabix_annotation(revel_file, "REVEL")
    ann_out = str(Path(outdir, REVEL_ANNOTATED))
    if is_vcf_path(revel_vcf, bcf=False):
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            revel_vcf,
            "INFO/REVEL",
            ann_out,
            outdir,
            "REVEL",
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=revel_file,
        )
    else:
        # Annovar REVEL TSV: #Chr, Start, End, Ref, Alt, REVEL
        annotate_vcf(
            ensure_vcf_prepared(input_file),
            revel_vcf,
            "CHROM,POS,-,REF,ALT,INFO/REVEL",
            ann_out,
            outdir,
            "REVEL",
            ['##INFO=<ID=REVEL,Number=1,Type=Float,Description="REVEL score">'],
            threads=params.threads,
            reference=lib.fasta,
            annotation_source=revel_file,
        )

    run_min_score_filter(
        ann_out, outdir, params.min_score, "REVEL", "revel", "REVEL", "vcf_revel_done"
    )


cmd_clinvar = vcf_input_handler(AnnotateClinvarParams, run_clinvar)
cmd_revel = vcf_input_handler(AnnotateRevelParams, run_revel)
