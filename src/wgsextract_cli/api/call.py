"""``call``: call variants from reads, phase calls or impute genotypes."""

from __future__ import annotations

from wgsextract_cli.api._runtime import CancelToken, ProgressCallback, execute
from wgsextract_cli.api._specs.call import CallMtParams as CallMtParams
from wgsextract_cli.api._specs.call import CallYParams as CallYParams
from wgsextract_cli.api._specs.call_clair3_onnx import (
    CallClair3OnnxParams as CallClair3OnnxParams,
)
from wgsextract_cli.api._specs.call_variants import CallAllParams as CallAllParams
from wgsextract_cli.api._specs.call_variants import CallCnvParams as CallCnvParams
from wgsextract_cli.api._specs.call_variants import CallImputeParams as CallImputeParams
from wgsextract_cli.api._specs.call_variants import CallPhaseParams as CallPhaseParams
from wgsextract_cli.api._specs.call_variants import CallSmallParams as CallSmallParams
from wgsextract_cli.api._specs.call_variants import CallSvParams as CallSvParams
from wgsextract_cli.core.results import CommandResult


def mt(
    params: CallMtParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call mitochondrial variants (output role ``mt_vcf``; the ``variants``
    metric counts them)."""
    from wgsextract_cli.commands.call.extract import run_mito_vcf

    return execute(params, run_mito_vcf, progress=progress, cancel=cancel, check=check)


def y(
    params: CallYParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call haploid variants on the selected Y contigs (output role ``y_vcf``;
    the ``variants`` metric counts them)."""
    from wgsextract_cli.commands.call.extract import run_ydna_vcf

    return execute(params, run_ydna_vcf, progress=progress, cancel=cancel, check=check)


def all(
    params: CallAllParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call the chosen types; each type's output carries its own role, and
    ``merge`` adds ``merged_variants``."""
    from wgsextract_cli.commands.call.all import run_call

    return execute(params, run_call, progress=progress, cancel=cancel, check=check)


def small(
    params: CallSmallParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call small variants (see `CallSmallParams` for callers and formats)."""
    from wgsextract_cli.commands.call.small import run_small

    return execute(params, run_small, progress=progress, cancel=cancel, check=check)


def cnv(
    params: CallCnvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call CNVs; output role ``copy_number_variants``."""
    from wgsextract_cli.commands.call.structural import run_cnv

    return execute(params, run_cnv, progress=progress, cancel=cancel, check=check)


def sv(
    params: CallSvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call SVs; output role ``structural_variants``, the ``caller`` metric
    names the tool chosen and ``caller_reason`` why."""
    from wgsextract_cli.commands.call.structural import run_sv

    return execute(params, run_sv, progress=progress, cancel=cancel, check=check)


def phase(
    params: CallPhaseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Phase a VCF with its reads; output roles ``phased_variants``,
    ``phase_blocks`` and, with ``haplotag``, ``haplotagged_alignments``."""
    from wgsextract_cli.commands.call.phasing import run_phase

    return execute(params, run_phase, progress=progress, cancel=cancel, check=check)


def impute(
    params: CallImputeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Impute a sample's genotypes; output role ``imputed_variants``."""
    from wgsextract_cli.commands.call.imputation import run_impute

    return execute(params, run_impute, progress=progress, cancel=cancel, check=check)


def clair3_onnx(
    params: CallClair3OnnxParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Score prepared tensors; output role ``clair3_probabilities``."""
    from wgsextract_cli.commands.call.clair3_onnx import run_inference

    return execute(params, run_inference, progress=progress, cancel=cancel, check=check)
