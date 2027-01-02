"""``qc``: quality reports for reads and variants.

``fastp`` trims reads; ``fastqc``, ``vcf`` and ``multiqc`` report on reads,
variants and earlier results. Outputs go to ``outdir``, else beside the
input."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.builds import BUILD_CHOICES as BUILD_CHOICES
from wgsextract_cli.core.messages import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.qc import SVD_PANEL_SUFFIXES as SVD_PANEL_SUFFIXES
from ._specs.qc import FastpParams as FastpParams
from ._specs.qc import FastqcParams as FastqcParams
from ._specs.qc import MultiqcParams as MultiqcParams
from ._specs.qc import QcContaminationParams as QcContaminationParams
from ._specs.qc import QcCoverageParams as QcCoverageParams
from ._specs.qc import QcSegmentsParams as QcSegmentsParams
from ._specs.qc import QcVcfParams as QcVcfParams
from ._specs.qc import _reports_input as _reports_input


def coverage(
    params: QcCoverageParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Exact coverage (or with ``quick=True``, a sampled estimate); outputs the
    coverage table (or the depth-bins TSV)."""
    from wgsextract_cli.commands.qc.coverage import run_coverage

    return execute(params, run_coverage, progress=progress, cancel=cancel, check=check)


def fastp(
    params: FastpParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Trim the reads (output roles ``trimmed_fastq_r1``, ``trimmed_fastq_r2``,
    ``fastp_report_json`` and ``fastp_report_html``)."""
    from contextlib import ExitStack
    from functools import partial

    from wgsextract_cli.commands.qc.commands import run_fastp
    from wgsextract_cli.commands.qc.fastp_publication import FastpPublication

    with ExitStack() as staging:
        publication = FastpPublication(staging)
        return execute(
            params,
            partial(run_fastp, publication=publication),
            progress=progress,
            cancel=cancel,
            check=check,
            _publish_result=publication.publish,
        )


def fastqc(
    params: FastqcParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Run FastQC (output roles ``fastqc_report_html`` and ``fastqc_report_zip``)."""
    from wgsextract_cli.commands.qc.commands import run_fastqc

    return execute(params, run_fastqc, progress=progress, cancel=cancel, check=check)


def multiqc(
    params: MultiqcParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the MultiQC report (output role ``multiqc_report``), or only the
    custom-content files (``multiqc_custom_content``) when ``metrics_only`` is
    set."""
    from wgsextract_cli.commands.qc.commands import run_multiqc

    return execute(params, run_multiqc, progress=progress, cancel=cancel, check=check)


def vcf(
    params: QcVcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a QC report (``vcf_stats``, ``variantqc_report`` or ``granite_qc_json``)."""
    from wgsextract_cli.commands.qc.commands import run_vcf_qc

    return execute(params, run_vcf_qc, progress=progress, cancel=cancel, check=check)


def contamination(
    params: QcContaminationParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Estimate contamination (output roles ``contamination_report`` and
    ``contamination_ancestry``)."""
    from wgsextract_cli.commands.qc.contamination import run_contamination

    return execute(
        params, run_contamination, progress=progress, cancel=cancel, check=check
    )


def segments(
    params: QcSegmentsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Find shared segments (roles segments, segment_blocks, segments_summary)."""
    from wgsextract_cli.commands.qc.segments import run_segments

    return execute(params, run_segments, progress=progress, cancel=cancel, check=check)


__all__ = [
    "QcSegmentsParams",
    "segments",
    "FastpParams",
    "FastqcParams",
    "MultiqcParams",
    "QcContaminationParams",
    "QcCoverageParams",
    "QcVcfParams",
    "contamination",
    "coverage",
    "fastp",
    "fastqc",
    "multiqc",
    "vcf",
]
