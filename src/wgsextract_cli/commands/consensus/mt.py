"""Mitochondrial consensus runner."""

import logging
import subprocess
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.consensus import ConsensusMtParams
from wgsextract_cli.commands._extract_common import (
    _CALLING_TOOLS,
    _call_haploid_variants,
    _extract_regions,
    _published,
    _setup,
    require_reference,
)
from wgsextract_cli.commands._extract_helpers import (
    cleanup_files,
    derive_output_path,
)
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
)
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.raw.cfasta_evidence import (
    extract_cfasta_consensus_fasta,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    get_chr_name,
)
from wgsextract_cli.core.warnings import print_warning


def run_mito_fasta(params: ConsensusMtParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        Path(outdir).mkdir(parents=True, exist_ok=True)
        out_fasta = derive_output_path(input_path, outdir, "_MT.fasta")
        extract_cfasta_consensus_fasta(input_path, ["chrM"], out_fasta)
        _published(out_fasta, "mt_fasta")
        return
    base = _setup(params, _CALLING_TOOLS)
    ref = require_reference(base.ref, "mitochondrial extraction", input_path)

    print_warning("ButtonMitoFASTA", threads=base.threads)

    chr_m = get_chr_name(input_path, "MT", base.cram_opt)
    out_bam = derive_output_path(input_path, base.outdir, "_MT_temp.bam")
    out_vcf = derive_output_path(input_path, base.outdir, "_MT_temp.vcf.gz")
    out_fasta = derive_output_path(input_path, base.outdir, "_MT.fasta")
    guard_alignment_output(out_bam, ref)

    temp = [out_bam, out_bam + ".bai", out_vcf, out_vcf + ".tbi"]
    try:
        with cleanup_files(
            temp=temp,
            on_failure=[out_fasta],
            preserve_outputs=atomic_outputs_enabled(),
        ):
            _extract_regions(base, input_path, out_bam, [chr_m], temporary=True)
            _call_haploid_variants(out_bam, ref, out_vcf)

            logging.info(
                SHARED_LOG_MESSAGES["generating_consensus"].format(output=out_fasta)
            )
            from wgsextract_cli.core.atomic_output import safe_output

            with safe_output(out_fasta) as staged, open(staged, "wb") as f:
                run_pipeline(
                    [
                        ["samtools", "faidx", ref, chr_m],
                        ["bcftools", "consensus", "-f", "-", "-H", "1", out_vcf],
                    ],
                    stdout=f,
                    description="Consensus generation",
                )
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Mito FASTA extraction failed: {e}") from e
    _published(out_fasta, "mt_fasta")


cmd_mito_fasta = cli_handler(ConsensusMtParams, run_mito_fasta)
