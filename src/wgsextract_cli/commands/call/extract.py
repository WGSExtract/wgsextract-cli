"""Mitochondrial and Y haploid variant calling runners."""

import logging
import subprocess
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.call import CallMtParams, CallYParams
from wgsextract_cli.commands._extract_common import (
    _CALLING_TOOLS,
    _call_haploid_variants,
    _extract_regions,
    _published,
    _published_y,
    _scope_suffix,
    _setup,
    _warn_if_female,
    require_reference,
    y_selection,
)
from wgsextract_cli.commands._extract_helpers import (
    cleanup_files,
    derive_output_path,
)
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
)
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.command_messages.extract import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.raw.cfasta_evidence import (
    extract_cfasta_region_vcf,
)
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    get_chr_name,
)
from wgsextract_cli.core.warnings import print_warning


def run_mito_vcf(params: CallMtParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        verify_dependencies(["bcftools", "samtools", "tabix"])
        log_dependency_info(["bcftools", "samtools", "tabix"])
        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        Path(outdir).mkdir(parents=True, exist_ok=True)
        out_vcf = derive_output_path(input_path, outdir, "_MT.vcf.gz")
        if params.ref is not None and params.ref.expanduser().is_file():
            with ConsensusFastaReader(input_path) as reader:
                chr_m = (
                    reader.resolve_contig("MT")
                    if reader.indexed
                    else next(
                        (
                            h.name
                            for h, _, _ in reader.iter_contigs()
                            if h.name.lower() in ("chrm", "mt", "m")
                        ),
                        None,
                    )
                )
            if chr_m is None:
                raise WGSExtractError(
                    f"{input_path} has no mitochondrial contig (chrM/MT)."
                )
            extract_cfasta_region_vcf(
                input_path, params.ref.expanduser(), [chr_m], out_vcf, haploid=True
            )
        else:
            from wgsextract_cli.commands._lineage.cfasta_mt import cfasta_mt_vcf
            from wgsextract_cli.core.atomic_output import safe_output

            with scratch_directory(outdir, prefix=".cfasta_mt_vcf_") as work:
                raw_vcf, _mapped = cfasta_mt_vcf(
                    input_path, params.ref, Path(work), str(Path(work, "mt.vcf.gz"))
                )
                with safe_output(out_vcf) as staged:
                    run_command(["bcftools", "view", "-Oz", "-o", staged, raw_vcf])
                ensure_vcf_indexed(out_vcf)
        _published(out_vcf, "mt_vcf")
        return
    base = _setup(params, _CALLING_TOOLS)
    ref = require_reference(base.ref, "mitochondrial extraction", input_path)

    print_warning("ButtonMitoVCF", threads=base.threads)

    chr_m = get_chr_name(input_path, "MT", base.cram_opt)
    out_bam = derive_output_path(input_path, base.outdir, "_MT_temp.bam")
    out_vcf = derive_output_path(input_path, base.outdir, "_MT.vcf.gz")
    guard_alignment_output(out_bam, ref)

    try:
        with cleanup_files(
            temp=[out_bam, out_bam + ".bai"],
            on_failure=[out_vcf],
            preserve_outputs=atomic_outputs_enabled(),
        ):
            _extract_regions(base, input_path, out_bam, [chr_m], temporary=True)
            logging.info(LOG_MESSAGES["calling_mito_variants"].format(output=out_vcf))
            _call_haploid_variants(out_bam, ref, out_vcf)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Mito VCF extraction failed: {e}") from e
    _published(out_vcf, "mt_vcf")


def run_ydna_vcf(params: CallYParams) -> None:
    use_ybrowse = params.ybrowse
    base = _setup(params, [*_CALLING_TOOLS, "bgzip"] if use_ybrowse else _CALLING_TOOLS)
    input_path = str(params.input)
    if use_ybrowse:
        from wgsextract_cli.commands.reads._ybrowse import call_ybrowse

        call_ybrowse(input_path, base)
        return
    ref = require_reference(base.ref, "Y extraction", input_path)

    print_warning("ButtonYOnlyVCF", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)

    selection = y_selection(input_path, base, params.y_scope, calls=True)
    out_vcf = derive_output_path(
        input_path, base.outdir, f"_Y{_scope_suffix(params.y_scope)}.vcf.gz"
    )

    try:
        with scratch_directory(base.outdir, prefix=".ydna_vcf_") as work:
            out_bam = str(Path(work, "y.bam"))
            _extract_regions(
                base, input_path, out_bam, selection.contigs, temporary=True
            )
            logging.info(LOG_MESSAGES["calling_y_variants"].format(output=out_vcf))
            _call_haploid_variants(out_bam, ref, out_vcf, original_alignment=input_path)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Y VCF extraction failed: {e}") from e
    _published_y(out_vcf, "y_vcf", selection)


cmd_mito_vcf = cli_handler(CallMtParams, run_mito_vcf)
cmd_ydna_vcf = cli_handler(CallYParams, run_ydna_vcf)
