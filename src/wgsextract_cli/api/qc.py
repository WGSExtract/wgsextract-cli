"""``qc``: quality reports for reads and variants, and fake test data.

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
from ._specs.qc import _ROH_BUILDS as _ROH_BUILDS
from ._specs.qc import SVD_PANEL_SUFFIXES as SVD_PANEL_SUFFIXES
from ._specs.qc import FakeDataParams as FakeDataParams
from ._specs.qc import FastpParams as FastpParams
from ._specs.qc import FastqcParams as FastqcParams
from ._specs.qc import MultiqcMetricsParams as MultiqcMetricsParams
from ._specs.qc import MultiqcParams as MultiqcParams
from ._specs.qc import QcAncestryParams as QcAncestryParams
from ._specs.qc import QcContaminationParams as QcContaminationParams
from ._specs.qc import QcRohParams as QcRohParams
from ._specs.qc import QcVcfParams as QcVcfParams
from ._specs.qc import RelateParams as RelateParams
from ._specs.qc import _reports_input as _reports_input


def fastp(
    params: FastpParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Trim the reads (output roles ``trimmed_fastq_r1``, ``trimmed_fastq_r2``,
    ``fastp_report_json`` and ``fastp_report_html``)."""
    from wgsextract_cli.commands.qc.commands import run_fastp

    return execute(params, run_fastp, progress=progress, cancel=cancel, check=check)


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
    """Write the MultiQC report (output role ``multiqc_report``)."""
    from wgsextract_cli.commands.qc.commands import run_multiqc

    return execute(params, run_multiqc, progress=progress, cancel=cancel, check=check)


def multiqc_metrics(
    params: MultiqcMetricsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the custom-content files (output role ``multiqc_custom_content``)."""
    from wgsextract_cli.commands.qc.commands import run_multiqc_metrics

    return execute(
        params, run_multiqc_metrics, progress=progress, cancel=cancel, check=check
    )


def vcf(
    params: QcVcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the VCF statistics (output role ``vcf_stats``)."""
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


def relate(
    params: RelateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare the inputs (see ``RelateParams``); output roles
    ``relate_samples``, ``relate_pairs``, ``somalier_sketch`` and
    ``somalier_report``."""
    from wgsextract_cli.commands.qc.relate import run_relate

    return execute(params, run_relate, progress=progress, cancel=cancel, check=check)


def ancestry(
    params: QcAncestryParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Estimate ancestry proportions (output role ``ancestry_table``)."""
    from wgsextract_cli.commands.qc.ancestry import run_ancestry

    return execute(params, run_ancestry, progress=progress, cancel=cancel, check=check)


def roh(
    params: QcRohParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Find runs of homozygosity (output roles ``roh_segments``, ``roh_report``
    and ``roh_markers``; ``details`` is the ``wgsextract.roh/1`` document)."""
    from wgsextract_cli.commands.qc.roh import run_roh

    return execute(params, run_roh, progress=progress, cancel=cancel, check=check)


def fake_data(
    params: FakeDataParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Generate the fake data (output roles ``reference``, ``alignment``,
    ``variants``, ``fastq_r1`` and ``fastq_r2``, by type)."""
    from wgsextract_cli.commands.qc import run_fake_data

    return execute(params, run_fake_data, progress=progress, cancel=cancel, check=check)


__all__ = [
    "FakeDataParams",
    "FastpParams",
    "FastqcParams",
    "MultiqcMetricsParams",
    "MultiqcParams",
    "QcAncestryParams",
    "QcContaminationParams",
    "QcRohParams",
    "QcVcfParams",
    "RelateParams",
    "ancestry",
    "contamination",
    "fake_data",
    "fastp",
    "fastqc",
    "multiqc",
    "multiqc_metrics",
    "relate",
    "roh",
    "vcf",
]
