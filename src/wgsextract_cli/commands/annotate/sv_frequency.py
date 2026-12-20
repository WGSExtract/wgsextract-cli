"""``annotate gnomad-sv``: population frequencies of SV calls from gnomAD-SV/gnomAD-LR."""

import logging
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from wgsextract_cli.api._specs.annotate import AnnotateGnomadSvParams
from wgsextract_cli.commands.vcf.annotation_helpers import annotation_context, resource
from wgsextract_cli.commands.vcf.inputs import vcf_input_handler
from wgsextract_cli.core import gnomad_sv
from wgsextract_cli.core import sv_frequency as svf
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING, CodedError
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_access,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.table_writer import provenance, write_table
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen, run_command

SV_FREQ_ANNOTATED = "sv_freq_annotated.vcf.gz"
SV_FREQ_TABLE = "sv_freq.tsv"


def _tables(
    params: AnnotateGnomadSvParams, root: str | None, build: str | None
) -> list[svf.SitesTable]:
    """The catalogues to search: for gnomAD-SV and for gnomAD-LR, the table
    given (or configured), else the library's verified one for the build."""
    given = {
        "sr": resource(params, "gnomad_sv_file", None),
        "lr": resource(params, "gnomad_lr_file", None),
    }
    for path in filter(None, given.values()):
        if not Path(f"{path}.tbi").is_file():
            raise UsageError(
                f"{path} has no tabix index; give a table from 'wgsextract data get "
                "gnomad-sv'."
            )
    if build not in ("hg38", "hg19") and not any(given.values()):
        raise UsageError(
            f"gnomAD SV frequencies are for GRCh38 and GRCh37; this VCF's build is "
            f"{build or 'unknown'}. Give --gnomad-sv-file for another build."
        )
    library = {cat.source: path for path, cat in gnomad_sv.tables_for(root, build)}
    ref_hint = f" --ref {shlex.quote(root)}" if root is not None else ""
    for source in gnomad_sv.SOURCES:
        cat = gnomad_sv.catalogue(source, build) if build else None
        if cat is not None and not given[source] and source not in library:
            library_table = gnomad_sv.folder(root) / cat.table
            if library_table.exists() or gnomad_sv.receipt_path(library_table).exists():
                raise WGSExtractError(
                    f"The installed {cat.label} ({cat.build}) SV table install is damaged: "
                    "the table or install metadata has changed or is unreadable since "
                    "install.\nTo fix this, run: wgsextract data get gnomad-sv "
                    f"--source {source} --build {build}{ref_hint}"
                )
    chosen = [given[s] or library.get(s) for s in gnomad_sv.SOURCES]
    tables = [
        svf.SitesTable(require_annotation_access(os.fspath(path)))
        for path in chosen
        if path
    ]
    for table in tables:
        if build and table.build and table.build != build:
            raise UsageError(
                f"{table.path} is a {table.build} table but this VCF is {build}; "
                "give a table for the VCF's build."
            )
    if not tables:
        raise CodedError(
            PUBLIC_DATA_MISSING,
            f"REQUIRED DATA MISSING: no gnomAD SV table for {build} in the "
            "reference library.\nTo fix this, run: wgsextract data get gnomad-sv"
            f"{ref_hint}",
        )
    if build == "hg38" and not (given["lr"] or "lr" in library):
        logging.info(
            "gnomAD-LR (long-read SVs) is not installed; 'wgsextract data get gnomad-sv "
            "--source lr' adds it."
        )
    return tables


def run_sv_freq(params: AnnotateGnomadSvParams) -> None:
    from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

    verify_dependencies(["bcftools", "tabix", "bgzip"])
    log_dependency_info(["bcftools", "tabix", "bgzip"])
    input_file, outdir, lib = annotation_context(params, SV_FREQ_ANNOTATED)
    samples = list_samples(input_file)
    index = vcf_sample_index(
        samples, params.sample, path=input_file, allow_sites_only=True
    )
    sample = samples[index] if index is not None else None
    build = canonical_build(lib.build)
    tables = _tables(params, lib.root, build)
    rule = svf.MatchRule(
        params.min_overlap, params.max_distance, params.min_size_similarity
    )
    logging.info(
        f"Matching SVs in {input_file} against {', '.join(t.source for t in tables)}"
    )
    out_vcf = Path(outdir, SV_FREQ_ANNOTATED)
    summary = svf.Summary()
    with tempfile.TemporaryFile() as err, safe_output(out_vcf) as staged:
        with (
            open(staged, "wb") as sink,
            popen(["bcftools", "view", input_file], stdout=subprocess.PIPE,
                  stderr=err, text=True) as reader,
            popen(bgzip_command("-c"), stdin=subprocess.PIPE, stdout=sink) as writer,
        ):  # fmt: skip
            assert reader.stdout is not None and writer.stdin is not None
            for line in svf.annotate_lines(
                reader.stdout, tables, rule, params.common_af, params.rare_af,
                summary, sample=sample, source=input_file,
            ):  # fmt: skip
                writer.stdin.write(line.encode())
        if reader.returncode or writer.returncode:
            err.seek(0)
            detail = err.read().decode(errors="replace").strip()[-500:]
            raise WGSExtractError(f"Reading {input_file} failed: {detail}")
        run_command(["tabix", "-f", "-p", "vcf", staged])

    table = Path(outdir, SV_FREQ_TABLE)
    write_table(
        table,
        svf.TABLE,
        summary.rows,
        metadata=provenance([input_file], reference_build=build, sample=summary.sample),
    )
    counts = {f"sv_{label}": summary.classes[label] for label in svf.CLASSES}
    fraction = summary.matched / summary.annotatable if summary.annotatable else 0.0
    result = current_result()
    result.add_output(out_vcf, "annotated_vcf", metrics={"variants": summary.records})
    result.add_output(
        table,
        "sv_frequencies",
        metrics={"svs": summary.annotatable, "sample": summary.sample},
    )
    result.add_metrics(
        svs=summary.annotatable,
        sv_matched=summary.matched,
        sv_matched_fraction=round(fraction, 4),
        sources=",".join(t.source for t in tables),
        common_af=params.common_af,
        rare_af=params.rare_af,
        sample=summary.sample,
        vcf_multisample=summary.multisample,
        **counts,
    )
    if summary.records and not summary.annotatable:
        warn(
            "no_svs",
            f"{input_file} has no deletions, duplications, insertions, inversions "
            "or CNVs on contigs gnomAD covers; nothing was annotated.",
        )
    logging.info(
        f"{summary.matched:,} of {summary.annotatable:,} SVs ({fraction:.1%}) are "
        f"eligible same-type matches in gnomAD: {summary.classes[svf.COMMON]:,} common, "
        f"{summary.classes[svf.LOW]:,} low-frequency, "
        f"{summary.classes[svf.RARE]:,} rare; {summary.classes[svf.NOVEL]:,} with "
        f"no eligible same-type match (nondirectional CNVs are unassessed, "
        f"not evidence of absence). Output: {out_vcf}"
    )


cmd_sv_freq = vcf_input_handler(AnnotateGnomadSvParams, run_sv_freq)
