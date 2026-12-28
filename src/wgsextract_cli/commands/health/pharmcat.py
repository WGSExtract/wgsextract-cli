"""`health pgx`: star-allele pharmacogenomics with PharmCAT.

PharmCAT (https://pharmcat.org) calls diplotypes and metabolizer phenotypes
(CYP2C19 *17/*17, Ultrarapid Metabolizer, ...) for the CPIC/DPWG genes from a
GRCh38 VCF and reports the matching prescribing guidance. It isn't packaged for
conda, so the user extracts its release ("pharmcat-pipeline-<version>.tar.gz")
into <reference library>/pharmcat, or points pharmcat_directory / --pharmcat-dir
at it; the `pharmcat` Pixi environment supplies its Python, Java and bcftools.

PharmCAT takes neither gVCF reference blocks nor every FORMAT field a caller
writes, so the input is first cut to PharmCAT's gene regions, given its contig
names, expanded from blocks to positions, and reduced to genotypes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from wgsextract_cli.api._specs.health import HealthPgxParams
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core import reference_evidence, runtime, variant_confidence
from wgsextract_cli.core.alignment.metadata import get_vcf_build
from wgsextract_cli.core.atomic_output import atomic_output, publication_lock
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.pharmcat_calls import GeneCall as GeneCall
from wgsextract_cli.core.pharmcat_calls import summarize as summarize
from wgsextract_cli.core.pharmcat_resources import (
    PIPELINE_FILES as PIPELINE_FILES,
)
from wgsextract_cli.core.pharmcat_resources import REFERENCE_FASTA as REFERENCE_FASTA
from wgsextract_cli.core.pharmcat_resources import ensure_reference
from wgsextract_cli.core.pixi_tools import pixi_env_tool
from wgsextract_cli.core.raw.cfasta_evidence import extract_cfasta_pgx_gvcf
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.reference_evidence_records import bcftools_gvcf_header
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import (
    chromosome_rename_mapping,
    ensure_vcf_indexed,
    ensure_vcf_prepared,
    vcf_chromosomes,
    vcf_header_chromosomes,
)

from .pharmcat_alignment import MAX_PILEUP_DEPTH, MIN_BASE_QUALITY, AlignmentPileup
from .pharmcat_evidence import EvidenceReport, expand

RELEASES_URL = "https://github.com/PharmGKB/PharmCAT/releases"


def pharmcat_directory(
    args: HealthPgxParams | argparse.Namespace, lib: ReferenceLibrary
) -> str:
    """The extracted PharmCAT pipeline: --pharmcat-dir, pharmcat_directory, or
    <reference library>/pharmcat."""
    directory = args.pharmcat_dir or (
        str(Path(root, "pharmcat")) if (root := lib.resource_root("pharmcat")) else None
    )
    missing = [
        name
        for name in PIPELINE_FILES
        if not directory or not Path(directory, name).is_file()
    ]
    if missing or directory is None:
        raise WGSExtractError(
            f"PharmCAT not found in {directory or '(no reference library)'} "
            f"(missing {', '.join(missing)}). PharmCAT is not started with missing "
            f"release files, since it can fetch them itself. Download pharmcat-pipeline-<version>"
            f".tar.gz from {RELEASES_URL}, extract it there (or set "
            "pharmcat_directory in config.toml, or pass --pharmcat-dir)."
        )
    release = absolute_path(directory)
    if (release / "pharmcat_pipeline").resolve().parent != release.resolve():
        raise WGSExtractError(
            "PharmCAT resolves its resources beside the real pipeline script. "
            f"Set --pharmcat-dir to the complete extracted release, not {release} "
            "with a pharmcat_pipeline link to another directory."
        )
    return str(release)


def _python(directory: str) -> list[str]:
    command = pixi_env_tool("pharmcat_python")
    if not command:
        raise WGSExtractError(
            "PharmCAT's environment isn't installed: pixi install --locked -e pharmcat"
        )
    return _tool_command_parts(command)


def prepare_input(
    input_vcf: str,
    directory: str,
    reference: str,
    work: str,
    params: HealthPgxParams | None = None,
    gvcf: str | None = None,
    *,
    alignment: AlignmentPileup | None = None,
    evidence_report: EvidenceReport | None = None,
    require_depth_gq: bool = True,
    fact_vcf: str | None = None,
    sex: str | None = None,
) -> str:
    """Subset and rename the input, expand reference evidence, and keep only GT."""
    regions = str(Path(directory, "pharmcat_regions.bed"))
    with open(regions, encoding="utf-8") as f:
        bed_lines = [line.split("\t") for line in f if line.strip()]
    pharmcat_chroms = sorted({fields[0] for fields in bed_lines})
    input_chroms = vcf_chromosomes(input_vcf)

    # The regions, in the input's names.
    to_input = dict(chromosome_rename_mapping(pharmcat_chroms, input_chroms))
    local_bed = str(Path(work, "regions.bed"))
    with open(local_bed, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(
            "\t".join([to_input.get(fields[0], fields[0]), *fields[1:]])
            for fields in bed_lines
        )
    subset = str(Path(work, "regions.vcf.gz"))
    run_command(["bcftools", "view", "-R", local_bed, "-Oz", "-o", subset, input_vcf])
    ensure_vcf_indexed(subset)

    renamed = subset
    subset_header = run_command(
        ["bcftools", "view", "-h", subset], capture_output=True
    ).stdout
    to_pharmcat = chromosome_rename_mapping(
        vcf_header_chromosomes(subset_header), pharmcat_chroms
    )
    if to_pharmcat:
        names = str(Path(work, "names.txt"))
        with open(names, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(f"{source} {target}\n" for source, target in to_pharmcat)
        renamed = str(Path(work, "renamed.vcf.gz"))
        run_command(["bcftools", "annotate", "--rename-chrs", names, "-Oz", "-o",
                     renamed, subset])  # fmt: skip
        ensure_vcf_indexed(renamed)

    prepared = str(Path(work, "prepared.vcf.gz"))
    expanded = expand(
        renamed,
        directory,
        reference,
        work,
        [(f[0], int(f[1]), int(f[2])) for f in bed_lines],
        variant_confidence.thresholds_from(params),
        gvcf,
        alignment=alignment,
        report=evidence_report,
        require_depth_gq=require_depth_gq,
        source_vcf=input_vcf,
        fact_vcf=fact_vcf,
        sex=sex,
    )
    # GATK/DRAGEN gVCFs keep ##GVCFBlock lines after expansion, and PharmCAT's
    # pipeline refuses any VCF that has them as a gVCF.
    header = run_command(["bcftools", "view", "-h", expanded], capture_output=True)
    header_file = str(Path(work, "header.txt"))
    with open(header_file, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(
            line + "\n"
            for line in header.stdout.splitlines()
            if not line.startswith("##GVCFBlock")
        )
    reheadered = str(Path(work, "reheadered.vcf.gz"))
    run_command(["bcftools", "reheader", "-h", header_file, "-o", reheadered, expanded])
    run_command(["bcftools", "annotate", "-x", "INFO,^FORMAT/GT", "-Oz", "-o",
                 prepared, reheadered])  # fmt: skip
    ensure_vcf_indexed(prepared)
    return prepared


def label_pgx_calls(
    input_vcf: str,
    work: str,
    params: HealthPgxParams,
    *,
    alignment: str | None = None,
    cohort_input: bool = False,
) -> variant_confidence.ConfidenceSummary:
    """Confidence labels for the input's calls in PharmCAT's gene regions
    (written by prepare_input to work/regions.bed, in the input's names): a
    diplotype is no better than the calls it rests on."""
    regions = str(Path(work, "regions.bed"))
    named: list[tuple[str, int, int, str]] = []
    with open(regions, encoding="utf-8") as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 3:
                name = fields[3].rpartition("=")[2] if len(fields) > 3 else ""
                named.append((fields[0], int(fields[1]), int(fields[2]), name))
    # evidence.vcf uses PharmCAT's names, rather than the source's names.
    evidence = str(Path(work, "evidence.vcf"))
    header = run_command(
        ["bcftools", "view", "-h", evidence], capture_output=True
    ).stdout
    chroms = vcf_header_chromosomes(header)
    mapping = dict(chromosome_rename_mapping([n[0] for n in named], chroms))
    return variant_confidence.label_vcf(
        evidence,
        None,
        variant_confidence.thresholds_from(params),
        region_names=[(mapping.get(c, c), s, e, n) for c, s, e, n in named],
        summary_columns=("PGX_STATE",),
        include_reference=True,
        samples=(input_vcf, alignment),
        cohort_input=cohort_input,
        suppress_rare_imputed=False,
    )


def merge_outside_calls(paths: Sequence[str | Path], merged: str) -> str:
    """One PharmCAT outside-call file from several (e.g. `health cyp2d6` and
    `health hla` output); each gene may be called by only one of them."""
    seen: dict[str, str] = {}
    lines = []
    for path in paths:
        if not Path(path).is_file():
            raise WGSExtractError(f"Outside-call file not found: {path}")
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip() or line.startswith("#"):
                    continue
                gene = line.split("\t", 1)[0].strip()
                if gene in seen:
                    raise WGSExtractError(
                        f"{gene} is called in both {seen[gene]} and {path}; "
                        "give PharmCAT one call per gene."
                    )
                seen[gene] = str(path)
                lines.append(line.rstrip("\r\n") + "\n")
    with open(merged, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(lines)
    logging.info(f"Outside calls for PharmCAT: {', '.join(seen) or 'none'}")
    return merged


def _depth_only_gvcf(vcf: str) -> bool:
    """Whether ``vcf`` is a WGS Extract gVCF whose reference blocks carry
    depth but no genotype quality (bcftools'), which the direct-input path,
    needing GQ, would turn into no-calls."""
    source = reference_evidence.ReferenceEvidence(vcf)
    return (
        source.provenance is not None
        and source.quality_model == reference_evidence.DEPTH_ONLY
    )


def _variant_records(vcf: str, work: str) -> str:
    """``vcf``'s records with an alternate genotype, without its reference
    blocks and the unseen ``<*>`` allele."""
    variants = str(Path(work, "variants.vcf.gz"))
    run_command(["bcftools", "view", "-i", 'GT="alt"', "--trim-alt-alleles",
                 "-Oz", "-o", variants, vcf])  # fmt: skip
    ensure_vcf_indexed(variants)
    return variants


def run_pharmcat(params: HealthPgxParams) -> None:
    from wgsextract_cli.core.variant_sample import indexed_vcf_copy
    from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

    verify_dependencies(["bcftools", "tabix", "samtools"])
    input_vcf = require_vcf_input(params)
    is_cfasta = is_cfasta_path(input_vcf)
    original_vcf = input_vcf
    if is_cfasta:
        if params.sample is not None:
            raise UsageError("--sample requires VCF input.")
        if params.alignment is not None:
            raise UsageError(
                "--alignment is not needed for cFASTA input; cFASTA already encodes reference calls."
            )
        with ConsensusFastaReader(input_vcf) as reader:
            sample = reader.sample
            cfasta_build = reader.build
        samples = [sample]
    else:
        samples = list_samples(input_vcf)
        sample = samples[vcf_sample_index(samples, params.sample, path=input_vcf)]
        cfasta_build = None
    current_result().add_metrics(vcf_sample=sample, vcf_multisample=len(samples) > 1)
    outdir = str(absolute_path(params.outdir or Path(input_vcf).parent))
    Path(outdir).mkdir(parents=True, exist_ok=True)
    lib = ReferenceLibrary(params.ref, None, input_path=input_vcf)
    # The library knows the build only when there is one; the VCF/cFASTA contigs
    # tell it either way.
    build = (cfasta_build if is_cfasta else get_vcf_build(input_vcf)) or lib.build
    if build and "38" not in build:
        kind_label = "cFASTA" if is_cfasta else "VCF"
        raise WGSExtractError(
            f"PharmCAT needs a GRCh38 {kind_label}; {input_vcf} is {build}."
        )
    directory = pharmcat_directory(params, lib)
    python = _python(directory)
    if params.alignment is not None:
        header = run_command(
            ["bcftools", "view", "-h", input_vcf], capture_output=True
        ).stdout
        if reference_evidence.header_declares_gvcf(header) or bcftools_gvcf_header(
            header
        ):
            raise UsageError("--alignment needs a variants-only VCF, not a gVCF.")
    gvcf = (
        None
        if is_cfasta or params.alignment is not None
        else reference_evidence.companion(input_vcf)
    )
    evidence_source = "companion_gvcf" if gvcf is not None else None
    if gvcf is not None:
        current_result().add_input(gvcf, reference_evidence.ROLE)
        logging.info(f"Reference evidence for absent PharmCAT sites: {gvcf}")
    if not is_cfasta:
        input_vcf = ensure_vcf_prepared(input_vcf)  # bgzipped and indexed
    reference = ensure_reference(directory)
    thresholds = {"min_depth": variant_confidence.thresholds_from(params).min_depth}
    stem = (
        input_stem(input_vcf)
        if is_cfasta
        else re.sub(r"\.(vcf(\.b?gz)?|bcf)$", "", Path(input_vcf).name, flags=re.I)
    )

    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_pharmcat_"
    ) as work:
        logging.info("Preparing the VCF for PharmCAT (its gene regions only)...")
        if is_cfasta:
            warn(
                "pgx_cfasta_no_depth",
                "cFASTA inputs do not store per-site DP/GQ; PharmCAT calls reflect "
                "the thresholds applied when the cFASTA was created.",
            )
            cfasta_gvcf, _ = extract_cfasta_pgx_gvcf(
                input_vcf,
                reference,
                Path(directory, "pharmcat_regions.bed"),
                Path(work, "cfasta_pgx.g.vcf.gz"),
            )
            calls = str(cfasta_gvcf)
            original_vcf = calls
        else:
            calls = input_vcf
        if len(samples) > 1:
            calls = indexed_vcf_copy(calls, work, sample, clean_cohort_info=True)
        if gvcf is not None:
            gvcf = reference_evidence.readable(gvcf, sample, Path(work))
            if gvcf is None:
                raise UsageError(
                    f"The companion gVCF does not contain sample {sample!r}."
                )
        alignment = None
        if params.alignment is not None:
            alignment = AlignmentPileup.checked(
                params.alignment, params.alignment_reference, calls, reference, lib
            )
            current_result().add_input(alignment.path, "alignment")
            current_result().add_input(alignment.reference, "alignment_reference")
            evidence_source = "alignment"
            thresholds.update(
                min_mapping_quality=reference_evidence.BCFTOOLS_MIN_MAPPING_QUALITY,
                min_base_quality=MIN_BASE_QUALITY,
                max_pileup_depth=MAX_PILEUP_DEPTH,
                max_non_reference_reads=0,
            )
            logging.info(
                f"Reference evidence for absent PharmCAT sites: {alignment.path}"
            )
        if alignment is None and gvcf is None and _depth_only_gvcf(calls):
            # call all --reference-evidence gvcf writes SNPs and indels only
            # as this gVCF: read its variants as the calls, and its depth-only
            # blocks as their reference evidence, as for a companion gVCF.
            logging.info(f"{input_vcf} is a depth-only gVCF: using its blocks as "
                         "the reference evidence for absent PharmCAT sites.")  # fmt: skip
            gvcf, calls = calls, _variant_records(calls, work)
            evidence_source = "input_gvcf"
        evidence_report = (
            EvidenceReport(evidence_source, thresholds) if evidence_source else None
        )
        cohort_input = len(samples) > 1
        prepared = prepare_input(
            calls, directory, reference, work, params, gvcf,
            alignment=alignment, evidence_report=evidence_report,
            require_depth_gq=not is_cfasta,
            fact_vcf=None if (is_cfasta or cohort_input) else original_vcf,
        )  # fmt: skip
        confidence = label_pgx_calls(
            original_vcf,
            work,
            params,
            # Keep the existing singleton lookup; in a cohort the alignment
            # must be checked and FREEMIX must be exact for that file.
            alignment=alignment.path
            if alignment is not None and cohort_input
            else None,
            cohort_input=cohort_input,
        )
        run_out = Path(work, "outputs")
        run_out.mkdir()
        command = [
            *python, str(Path(directory, "pharmcat_pipeline")), prepared,
            "-o", str(run_out), "-bf", stem, "-reporterHtml", "-reporterJson",
        ]  # fmt: skip
        if params.absent_to_ref:
            command.append("--absent-to-ref")
        if runtime.is_windows_host():
            # PharmCAT 3.4.0 compares the unset process count with Windows'
            # limit of 61 and fails; pass its own default, within that limit.
            cpus = os.cpu_count() or 1
            command += ["-cp", str(1 if cpus < 3 else min(61, max(2, cpus - 2)))]
        # The pipeline has no outside-call flag: it uses `<base name>.outside.tsv`
        # beside its preprocessed VCF, which it writes to the output directory.
        outside = str(run_out / f"{stem}.outside.tsv")
        if params.outside_call:
            merge_outside_calls(params.outside_call, outside)
            for path in params.outside_call:
                current_result().add_input(path, "pharmcat_outside_call")
        used_outside_calls = bool(params.outside_call)
        logging.info("Running PharmCAT...")
        try:
            # PharmCAT looks for its jar in cwd before the release directory.
            # Use private staging so an unrelated jar cannot shadow it.
            run_command(command, cwd=work)
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(f"PharmCAT failed (exit {e.returncode}).") from e
        try:
            rows = summarize(str(run_out / f"{stem}.phenotype.json"))
        except (OSError, ValueError) as e:
            raise WGSExtractError(
                f"PharmCAT did not produce readable phenotypes: {e}"
            ) from e
        generated = {path.name for path in run_out.iterdir()}
        for path in run_out.iterdir():
            target = Path(outdir, path.name)
            if path.is_dir():
                shutil.copytree(path, target, dirs_exist_ok=True)
            elif path.name == f"{stem}.outside.tsv":
                # This basename can also be a health paralogs outside call.
                with publication_lock(target):
                    move_file(path, target)
            else:
                move_file(path, target)
        if used_outside_calls:
            current_result().add_output(
                Path(outdir, f"{stem}.outside.tsv"), "pharmcat_outside_calls"
            )

    from wgsextract_cli.core.output_location import reports_dir_for

    report_dir = reports_dir_for(outdir)
    report_dir.mkdir(parents=True, exist_ok=True)
    report = str(report_dir / f"{stem}.report.html")
    for suffix, role in (
        ("report.html", "pharmcat_report"),
        ("report.json", "pharmcat_report_json"),
        ("phenotype.json", "pharmcat_phenotypes"),
    ):
        if f"{stem}.{suffix}" in generated:
            src_report = Path(outdir, f"{stem}.{suffix}")
            dst_report = report_dir / f"{stem}.{suffix}"
            if src_report.is_file() and src_report != dst_report:
                move_file(src_report, dst_report)
            current_result().add_output(dst_report, role)
    table = str(report_dir / f"{stem}.confidence.tsv")
    variant_confidence.write_table(
        table, confidence, ("gene", "PGX_STATE"), "Calls in PharmCAT gene regions"
    )
    variant_confidence.record(
        confidence, output=None, role="pgx_calls", what="calls in PharmCAT genes",
        table=table,
    )  # fmt: skip
    result = current_result()
    details = {
        **(result.details or {}),
        "pharmcat_genes": [asdict(row) for row in rows],
    }
    if evidence_report is not None:
        summary = evidence_report.summary()
        evidence_path = Path(outdir, f"{stem}.reference-evidence.json")
        with atomic_output(evidence_path) as staged:
            Path(staged).write_text(
                json.dumps(
                    {**summary, "missing_positions": evidence_report.missing_positions},
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
        result.add_output(evidence_path, "pharmcat_reference_evidence")
        details["pharmcat_reference_evidence"] = summary
    result.set_details(details)
    for status in ("resolved", "ambiguous", "no_call"):
        current_result().metrics[f"pharmcat_genes_{status}"] = sum(
            row.status == status for row in rows
        )
    for row in rows:
        logging.info(f"  {row.gene:<9} {row.diplotype:<22} {row.phenotype}")
    logging.info(f"PharmCAT report: {report}")
    if not used_outside_calls and runtime.is_windows_host():
        warn(
            "no_call",
            "CYP2D6 not called, nor HLA-A/HLA-B: PharmCAT can't call them from a "
            "VCF. `health cyp2d6` doesn't run on Windows (pass CYP2D6 calls made "
            "elsewhere with --outside-call), and HLA-A/HLA-B calls come from "
            "`health hla` via --outside-call.",
            gene="CYP2D6",
        )
    elif not used_outside_calls:
        logging.info(
            "CYP2D6 and HLA-A/HLA-B need calls PharmCAT can't make from a VCF: "
            "pass them with --outside-call (from `health cyp2d6` / `health hla`)."
        )


cmd_pharmcat = vcf_input_handler(HealthPgxParams, run_pharmcat)
