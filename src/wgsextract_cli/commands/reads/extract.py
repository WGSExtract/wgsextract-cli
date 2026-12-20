"""Read extraction and alignment subset runners."""

import logging
import subprocess
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.reads import ReadsSubsetParams
from wgsextract_cli.api._specs.reads.extract import ReadsExtractParams
from wgsextract_cli.commands._extract_common import (
    _SAMTOOLS,
    _bed_multi_args,
    _extract_regions,
    _published,
    _published_y,
    _scope_suffix,
    _setup,
    _warn_if_female,
    y_selection,
)
from wgsextract_cli.commands._extract_helpers import (
    BaseArgs,
    alignments_to_fastq,
    derive_output_path,
    region_or_gene,
)
from wgsextract_cli.commands.reads._locus import extracted_locus
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
    staged_alignment_output,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.command_messages.extract import LOG_MESSAGES
from wgsextract_cli.core.output_checks import (
    bam_has_reads,
    warn_if_no_reads,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.region_selection import (
    is_region_file,
    normalized_regions,
    region_output_suffix,
)
from wgsextract_cli.core.resource_policy import samtools_thread_args
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    get_chr_name,
)
from wgsextract_cli.core.warnings import print_warning


def run_mt_bam(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    mt_chr = get_chr_name(input_path, "MT", base.cram_opt)
    out_file = derive_output_path(input_path, base.outdir, "_mtDNA.bam")

    logging.info(LOG_MESSAGES["extracting_mt"].format(mt_chr=mt_chr, output=out_file))
    try:
        _extract_regions(
            base, input_path, out_file, [mt_chr], contents=f"{mt_chr} reads"
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"mtDNA extraction failed: {e}") from e
    _published(out_file, "mt_bam")


def run_bam_subset(params: ReadsSubsetParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)
    if params.wes:
        _wes_subset(params, base, input_path)
        return
    assert params.fraction is not None
    region = region_or_gene(params.region, params.gene, input_path, base.ref)
    bed = is_region_file(region)
    regions = (
        _samtools_regions(input_path, region, base.cram_opt)
        if region and not bed
        else []
    )

    out_file = derive_output_path(input_path, base.outdir, "_subset.bam")
    guard_alignment_output(
        out_file, *(p for p in (base.ref, region if bed else None) if p)
    )
    logging.info(
        LOG_MESSAGES["subsetting_file"].format(
            fraction=params.fraction, output=out_file
        )
    )
    try:
        with staged_alignment_output(out_file, indexed=False) as staged:
            run_command(
                [
                    "samtools",
                    "view",
                    "-bh",
                    "-s",
                    str(params.fraction),
                    *base.cram_opt,
                    *samtools_thread_args(base.threads),
                ]
                + (
                    [*_bed_multi_args(input_path, region), "-L", region]
                    if bed and region
                    else ["-M"]
                    if len(regions) > 1
                    else []
                )
                + ["-o", staged, "--", input_path, *regions]
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"BAM subsetting failed: {e}") from e
    _published(out_file, "subset_bam")


def _wes_subset(params: ReadsSubsetParams, base: BaseArgs, input_path: str) -> None:
    """The reads in the library's exome regions, optionally a fraction of them."""
    from wgsextract_cli.core.wes_regions import wes_bed

    fraction = params.fraction
    sampled = fraction is not None and fraction < 1
    suffix = "_WES_subset.bam" if sampled else "_WES.bam"
    out_file = derive_output_path(input_path, base.outdir, suffix)
    contigs = sequence_lengths(get_bam_header(input_path, base.cram_opt))
    logging.info(LOG_MESSAGES["subsetting_wes"].format(output=out_file))
    try:
        with wes_bed(contigs, base.outdir, base.ref) as bed:
            if sampled:
                guard_alignment_output(out_file, *(p for p in (base.ref, bed) if p))
                multi = _bed_multi_args(input_path, bed)
                with staged_alignment_output(out_file) as staged:
                    run_command(
                        ["samtools", "view", "-bh", *multi, "-s", str(fraction)]
                        + [*base.cram_opt, "-@", base.threads, "-L", bed]
                        + ["-o", staged, "--", input_path]
                    )
                    run_sam_index(staged, threads=base.threads)
                warn_if_no_reads(out_file, "reads in the exome regions")
            else:
                _extract_regions(
                    base,
                    input_path,
                    out_file,
                    [],
                    bed=bed,
                    contents="reads in the exome regions",
                )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"WES extraction failed: {e}") from e
    _published(out_file, "wes_bam")


def run_ydna_bam(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    print_warning("ButtonYOnlyBAM", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)

    use_poz = params.poz
    selection = y_selection(input_path, base, params.y_scope)
    chr_y = selection.contigs[0]
    suffix = "_Y_poz.bam" if use_poz else f"_Y{_scope_suffix(params.y_scope)}.bam"
    out_bam = derive_output_path(input_path, base.outdir, suffix)

    read = chr_y if use_poz else ", ".join(selection.contigs)
    logging.info(LOG_MESSAGES["extracting_y"].format(chr_y=read, output=out_bam))
    try:
        if use_poz:
            from wgsextract_cli.commands.reads._poz import poz_bed

            contigs = sequence_lengths(get_bam_header(input_path, base.cram_opt))
            with poz_bed(contigs, chr_y, base.outdir) as bed:
                _extract_regions(
                    base,
                    input_path,
                    out_bam,
                    [chr_y],
                    bed=bed,
                    contents=f"{chr_y} reads overlapping Poz regions",
                    empty_hint="the Poz preset covers only selected Y regions",
                )
        else:
            _extract_regions(
                base,
                input_path,
                out_bam,
                selection.contigs,
                contents=f"{', '.join(selection.contigs)} reads",
                empty_hint="a female sample has none",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y BAM extraction failed: {e}") from e
    _published_y(out_bam, "y_bam", selection, bam=out_bam)


def _is_variant_input_path(path: str) -> bool:
    lower = path.lower()
    return lower.endswith(
        (
            ".g.vcf.gz",
            ".g.vcf.bgz",
            ".gvcf.gz",
            ".gvcf.bgz",
            ".vcf.gz",
            ".vcf.bgz",
            ".g.vcf",
            ".gvcf",
            ".vcf",
            ".bcf",
        )
    )


def run_y_mt_extract(params: ReadsExtractParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        from wgsextract_cli.commands.reads._yfull import y_mt_from_cfasta

        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        y_mt_from_cfasta(input_path, outdir, ref=params.ref, t2t=params.t2t)
        return
    if _is_variant_input_path(input_path):
        from wgsextract_cli.commands.reads._yfull import y_mt_from_gvcf

        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        y_mt_from_gvcf(input_path, outdir, ref=params.ref, t2t=params.t2t)
        return
    base = _setup(params, _SAMTOOLS)

    print_warning("ButtonYMTBAM", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)
    if params.t2t:
        from wgsextract_cli.commands.reads._yfull import y_mt_t2t

        y_mt_t2t(base, input_path, params.threads, ref=params.ref)
        return

    selection = y_selection(input_path, base, params.y_scope, mt=True)
    out_bam = derive_output_path(
        input_path, base.outdir, f"_Y_MT{_scope_suffix(params.y_scope)}.bam"
    )

    logging.info(LOG_MESSAGES["extracting_y_mt"].format(output=out_bam))
    try:
        _extract_regions(
            base,
            input_path,
            out_bam,
            selection.contigs,
            contents=f"{' or '.join(selection.contigs)} reads",
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y+MT extraction failed: {e}") from e
    _published_y(out_bam, "y_mt_bam", selection, bam=out_bam)


def run_unmapped(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    print_warning("ButtonUnmappedBAM", threads=base.threads)

    out_bam = derive_output_path(input_path, base.outdir, "_unmapped.bam")
    if base.ref:
        guard_alignment_output(out_bam, base.ref)

    logging.info(LOG_MESSAGES["extracting_unmapped"].format(output=out_bam))
    try:
        with staged_alignment_output(out_bam, indexed=False) as staged:
            # -f 4 gets unmapped reads
            run_command(
                [
                    "samtools",
                    "view",
                    "-bh",
                    "-f",
                    "4",
                    *base.cram_opt,
                    "-@",
                    base.threads,
                ]
                + ["-o", staged, input_path]
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Unmapped extraction failed: {e}") from e
    _published(out_bam, "unmapped_bam")
    if bam_has_reads(out_bam) is False:
        # Unlike the other extractions, none can be right: an aligner that
        # dropped its unmapped reads.
        logging.info(f"{input_path} has no unmapped reads.")
    if params.fastq:
        assert base.memory is not None
        fastqs = {
            role: derive_output_path(input_path, base.outdir, f"_unmapped_{tag}")
            for role, tag in (
                ("fastq_r1", "R1.fastq.gz"),
                ("fastq_r2", "R2.fastq.gz"),
                ("fastq_other", "SE.fastq.gz"),
                ("fastq_singletons", "singletons.fastq.gz"),
            )
        }
        alignments_to_fastq(
            out_bam,
            fastqs["fastq_r1"],
            fastqs["fastq_r2"],
            threads=base.threads,
            memory=base.memory,
            temp_parent=base.outdir,
            out_other=fastqs["fastq_other"],
            out_singletons=fastqs["fastq_singletons"],
        )
        for role, path in fastqs.items():
            if Path(path).is_file():
                _published(path, role)


def _samtools_regions(path: str, region: str, cram_opt: list[str]) -> list[str]:
    try:
        return normalized_regions(
            region,
            sequence_lengths(get_bam_header(path, cram_opt)) or None,
            brace_contigs=True,
        )
    except ValueError as exc:
        raise UsageError(f"--region: {exc}") from exc


def run_custom(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)
    region = region_or_gene(
        params.literal_region or params.region, params.gene, input_path, base.ref
    )
    assert region  # ReadsExtractParams requires a region or gene.

    is_bed = is_region_file(region)
    label = Path(region).name if is_bed else region
    region_suffix = region_output_suffix(region)
    out_bam = derive_output_path(input_path, base.outdir, f"_{region_suffix}.bam")

    logging.info(
        LOG_MESSAGES["extracting_region"].format(region=region, output=out_bam)
    )
    try:
        if is_bed:
            _extract_regions(
                base, input_path, out_bam, [], bed=region, contents=f"reads in {label}"
            )
        else:
            _extract_regions(
                base,
                input_path,
                out_bam,
                _samtools_regions(input_path, region, base.cram_opt),
                contents=f"reads in {label}",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Custom extraction failed: {e}") from e
    locus = extracted_locus(region, out_bam)
    current_result().add_output(
        out_bam, "region_bam", metrics={"locus": locus} if locus else None
    )


def run_reads_extract(params: ReadsExtractParams) -> None:
    if params.region == "mt":
        run_mt_bam(params)
    elif params.region == "y":
        run_ydna_bam(params)
    elif params.region == "ymt":
        run_y_mt_extract(params)
    elif params.region == "unmapped":
        run_unmapped(params)
    else:
        run_custom(params)


cmd_reads_extract = cli_handler(ReadsExtractParams, run_reads_extract)
cmd_bam_subset = cli_handler(ReadsSubsetParams, run_bam_subset)
