"""``reads region``: one region (chrM, chrY, both, or autosomes and X) as any
of a BAM, a VCF and a consensus FASTA."""

import logging
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.reads import ExtractRegionParams
from wgsextract_cli.commands._extract_helpers import (
    BaseArgs,
    cleanup_files,
    derive_output_path,
)
from wgsextract_cli.core import ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled, safe_output
from wgsextract_cli.core.output_checks import warn_if_no_variants
from wgsextract_cli.core.raw.cfasta_evidence import (
    extract_cfasta_consensus_fasta,
    extract_cfasta_region_vcf,
)
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import ploidy_args, sex_samples_args
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, run_pipeline
from wgsextract_cli.core.variant_files import ensure_vcf_indexed, get_chr_name
from wgsextract_cli.core.vcf_output import uppercase_vcf


@dataclass(frozen=True)
class _Target:
    label: str  # output name part: <input>_<label>.vcf.gz / .fasta
    role: str  # output role prefix: <role>_bam, <role>_vcf, <role>_fasta
    bam_suffix: str
    reads: str  # what the BAM holds, for the no-reads warning
    has_y: bool


_TARGETS = {
    "mt": _Target("MT", "mt", "_mtDNA.bam", "chrM reads", False),
    "y": _Target("Y", "y", "_Y.bam", "chrY reads", True),
    "ymt": _Target("Y_MT", "y_mt", "_Y_MT.bam", "chrY or chrM reads", True),
    "autox": _Target(
        "autosomes_X", "autox", "_autosomes_X.bam", "autosome or chrX reads", False
    ),
}
_AUTOSOMES_X = [*map(str, range(1, 23)), "X"]


def _contigs(target: str, input_path: str, cram_opt: list[str]) -> list[str]:
    """The mt or autox target's contigs as the alignment names them."""
    if target == "mt":
        return [get_chr_name(input_path, "MT", cram_opt)]
    present = sequence_lengths(get_bam_header(input_path, cram_opt))
    contigs = [
        name
        for number in _AUTOSOMES_X
        for name in (f"chr{number}", number)
        if name in present
    ]
    if not contigs:
        raise WGSExtractError(
            f"{input_path} names no autosomes or chrX (1-22, X or chr1-chr22, chrX)."
        )
    return contigs


def run_region(params: ExtractRegionParams) -> None:
    from wgsextract_cli.commands._extract_common import (
        _CALLING_TOOLS,
        _SAMTOOLS,
        _published,
        _published_y,
        _scope_suffix,
        _setup,
        _warn_if_female,
        require_reference,
        y_selection,
    )

    target = _TARGETS[params.target]
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        _run_cfasta_region(params, target, input_path)
        return
    keep_vcf = params.vcf and not params.ybrowse  # --ybrowse writes its own
    calls = params.fasta or keep_vcf
    tools = _CALLING_TOOLS if calls or params.ybrowse else _SAMTOOLS
    base = _setup(params, [*tools, "bgzip"] if params.ybrowse else tools)
    input_path = str(params.input)
    ref = require_reference(base.ref, "region calling", input_path) if calls else None
    selection = (
        y_selection(
            input_path, base, params.y_scope, mt=params.target == "ymt", calls=calls
        )
        if target.has_y
        else None
    )
    contigs = (
        selection.contigs
        if selection
        else _contigs(params.target, input_path, base.cram_opt)
    )
    if target.has_y and not params.ybrowse:  # call_ybrowse warns itself
        _warn_if_female(input_path, base.outdir, base.ref)

    def out(suffix: str) -> str:
        return derive_output_path(input_path, base.outdir, suffix)

    label = target.label + _scope_suffix(params.y_scope)
    bam_suffix = target.bam_suffix.replace(
        ".bam", f"{_scope_suffix(params.y_scope)}.bam"
    )
    out_bam = out("_Y_poz.bam" if params.poz else bam_suffix)
    out_vcf = out(f"_{label}.vcf.gz")
    out_fasta = out(f"_{label}.fasta")
    outputs = [
        *([out_vcf, out_vcf + ".tbi"] if keep_vcf else []),
        *([out_fasta] if params.fasta else []),
    ]

    def publish(path: str, role: str) -> None:
        if selection:
            bam = out_bam if params.bam else None
            _published_y(path, role, selection, bam=bam)
        else:
            _published(path, role)

    logging.info(
        f"Extracting {', '.join(contigs)} from {input_path} into {base.outdir}..."
    )
    try:
        with (
            cleanup_files(
                on_failure=outputs, preserve_outputs=atomic_outputs_enabled()
            ),
            tempfile.TemporaryDirectory(
                dir=scratch_parent(base.outdir), prefix=".region_"
            ) as work,
        ):
            if params.bam:
                _write_bam(base, input_path, out_bam, contigs, target, params.poz)
                publish(out_bam, f"{target.role}_bam")
            if calls:
                assert ref is not None
                vcf = out_vcf if keep_vcf else str(Path(work, "calls.vcf.gz"))
                if params.target == "autox":
                    _call_diploid_snps(
                        base, input_path, ref, contigs, vcf, threads=params.threads
                    )
                else:
                    _call_haploid(base, input_path, ref, contigs, vcf)
                if keep_vcf:
                    publish(out_vcf, f"{target.role}_vcf")
                if params.fasta:
                    _consensus(ref, contigs, vcf, out_fasta, params.target == "autox")
                    publish(out_fasta, f"{target.role}_fasta")
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Region extraction failed: {e}") from e
    if params.ybrowse:
        from wgsextract_cli.commands.reads._ybrowse import call_ybrowse

        call_ybrowse(input_path, base)


def _run_cfasta_region(
    params: ExtractRegionParams, target: _Target, input_path: str
) -> None:
    """``reads region`` on a ``.cfa`` / ``.cfa.gz`` file (FASTA and/or VCF)."""
    from wgsextract_cli.commands._extract_common import (
        _published,
        _scope_suffix,
        require_reference,
    )
    from wgsextract_cli.core.chromosomes import match_chromosome_name
    from wgsextract_cli.core.dependency_checks import (
        log_dependency_info,
        verify_dependencies,
    )
    from wgsextract_cli.core.reference_resolver import ReferenceLibrary
    from wgsextract_cli.core.utils import UsageError

    if params.bam or params.ybrowse:
        raise UsageError(
            "cFASTA inputs contain consensus sequences, not alignment reads; "
            "use --fasta and/or --vcf instead of --bam or --ybrowse."
        )
    if not params.fasta and not params.vcf:
        raise UsageError("Choose --fasta and/or --vcf when extracting from a cFASTA.")

    outdir = str(
        (params.outdir or Path(input_path).expanduser().absolute().parent)
        .expanduser()
        .absolute()
    )
    Path(outdir).mkdir(parents=True, exist_ok=True)
    with ConsensusFastaReader(input_path) as reader:
        available = (
            list(reader.contig_lengths)
            if reader.indexed
            else [h.name for h, _, _ in reader.iter_contigs()]
        )
    wanted_keys = (
        ["MT"]
        if params.target == "mt"
        else ["Y"]
        if params.target == "y"
        else ["Y", "MT"]
        if params.target == "ymt"
        else list(_AUTOSOMES_X)
    )
    contigs = [
        matched
        for key in wanted_keys
        if (matched := match_chromosome_name(key, available)) is not None
    ]
    if not contigs:
        raise WGSExtractError(
            f"{input_path} contains none of the contigs for target '{params.target}'."
        )

    label = target.label + _scope_suffix(params.y_scope)
    if params.fasta:
        out_fasta = derive_output_path(input_path, outdir, f"_{label}.fasta")
        extract_cfasta_consensus_fasta(input_path, contigs, out_fasta)
        _published(out_fasta, f"{target.role}_fasta")
    if params.vcf:
        verify_dependencies(["bcftools", "samtools", "tabix"])
        log_dependency_info(["bcftools", "samtools", "tabix"])
        lib = ReferenceLibrary(
            str(params.ref) if params.ref else None, None, input_path=input_path
        )
        ref = require_reference(lib.fasta, "region VCF extraction", input_path)
        out_vcf = derive_output_path(input_path, outdir, f"_{label}.vcf.gz")
        extract_cfasta_region_vcf(
            input_path,
            ref,
            contigs,
            out_vcf,
            haploid=params.target != "autox",
        )
        _published(out_vcf, f"{target.role}_vcf")


def _write_bam(
    base: BaseArgs,
    input_path: str,
    out_bam: str,
    contigs: list[str],
    target: _Target,
    poz: bool,
) -> None:
    from wgsextract_cli.commands._extract_common import _extract_regions

    if not poz:
        hint = "a female sample has none" if target.has_y else ""
        _extract_regions(
            base, input_path, out_bam, contigs, contents=target.reads, empty_hint=hint
        )
        return
    from wgsextract_cli.commands.reads._poz import poz_bed

    lengths = sequence_lengths(get_bam_header(input_path, base.cram_opt))
    with poz_bed(lengths, contigs[0], base.outdir) as bed:
        _extract_regions(
            base,
            input_path,
            out_bam,
            contigs,
            bed=bed,
            contents=f"{contigs[0]} reads overlapping Poz regions",
            empty_hint="the Poz preset covers only selected Y regions",
        )


def _call_haploid(
    base: BaseArgs, input_path: str, ref: str, contigs: list[str], out_vcf: str
) -> None:
    """chrM / chrY variants, indels included, called haploid."""
    if not atomic_outputs_enabled():
        for stale in (out_vcf + ".tbi", out_vcf + ".csi"):
            Path(stale).unlink(missing_ok=True)
    logging.info(f"Calling {', '.join(contigs)} variants into {out_vcf}...")
    with safe_output(out_vcf) as staged:
        run_pipeline(
            [
                ["bcftools", "mpileup", "-Ou", "-f", ref, "-r", ",".join(contigs)]
                + ["--threads", base.threads, input_path],
                *uppercase_vcf(["bcftools", "call", "--ploidy", "1", "-mv"], staged),
            ],
            description="Variant calling",
        )
    ensure_vcf_indexed(out_vcf)
    _count(out_vcf, ref)


def _call_diploid_snps(
    base: BaseArgs,
    input_path: str,
    ref: str,
    contigs: list[str],
    out_vcf: str,
    *,
    threads: int | None,
) -> None:
    """Autosome and chrX SNPs, called contig by contig as ``call small --parallel``
    does, chrX with the sample's sex-aware ploidy."""
    from wgsextract_cli.commands.call.contig_calling import (
        call_small_variants,
        calling_contigs,
    )
    from wgsextract_cli.commands.call.setup import caller_setup

    region = ",".join(contigs)
    setup = caller_setup(
        input_path,
        threads=threads,
        outdir=base.outdir,
        ref=ref,
        region=region,
        qc_min_depth=None,
    )
    ploidy = ploidy_args(None, None, setup.lib, options=None)
    profile, prior = ultima.bcftools_options(input_path)
    logging.info(f"Calling autosome and chrX SNPs into {out_vcf}...")
    with (
        safe_output(out_vcf) as staged,
        sex_samples_args(
            input_path, base.outdir, ploidy, region=region, reference=ref
        ) as sex_args,
    ):
        call_small_variants(
            input_path,
            ref,
            staged,
            threads=setup.threads,
            region=region,
            profile=profile,
            call_args=[*ploidy, *sex_args, *(["-P", "0"] if prior is None else prior)],
            contigs=calling_contigs(
                input_path, ref, setup.threads, region, parallel=True
            ),
        )
    ensure_vcf_indexed(out_vcf)
    _count(out_vcf, ref)


def _count(vcf: str, ref: str) -> None:
    current_result().add_metrics(variants=warn_if_no_variants(vcf, ref))


def _consensus(
    ref: str, contigs: list[str], vcf: str, out_fasta: str, diploid: bool
) -> None:
    """The reference's contigs with the calls applied: a haploid call's allele,
    or a diploid genotype as its IUPAC code."""
    logging.info(f"Writing the consensus FASTA {out_fasta}...")
    with safe_output(out_fasta) as staged, open(staged, "wb") as f:
        run_pipeline(
            [
                ["samtools", "faidx", ref, *contigs],
                ["bcftools", "consensus", "-f", "-", "-H"]
                + ["I" if diploid else "1", vcf],
            ],
            stdout=f,
            description="Consensus generation",
        )


cmd_region = cli_handler(ExtractRegionParams, run_region)
