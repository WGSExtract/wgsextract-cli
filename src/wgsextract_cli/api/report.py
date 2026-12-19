"""``report``: build or compare a sample's local HTML, Markdown and JSON report.

``make`` summarises what earlier runs left in the sample folder (their
result manifests and the sample workspace): overview and QC, lineage,
pharmacogenomics, ClinVar pathogenic calls in the ACMG SF genes (or another
gene list), the microarray export and, with ``pgx_context``, CPIC guidance
for the medications a person lists. It runs no analysis; its only network
use, only with ``download`` permission, is fetching a missing built-in gene
list or the pinned CPIC database release into the reference library::

    res = api.report.make(api.ReportMakeParams(workspace=Path("HG002")))
    report = res.details          # the wgsextract.report/1 document

Every finding has a confidence label, its evidence (file relative to the
sample folder, plus region) and the "technical result, not diagnosis"
disclaimer. See docs/personal-report.md. ``diff`` compares two runs' result
manifests semantically.
"""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core import gene_lists as gene_lists
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._specs.report import HirisPlexParams as HirisPlexParams
from ._specs.report import ReportDiffParams as ReportDiffParams
from ._specs.report import ReportMakeParams as ReportMakeParams
from ._specs.report import _workspace_param as _workspace_param

__all__ = [
    "HirisPlexParams",
    "ReportDiffParams",
    "ReportMakeParams",
    "diff",
    "hirisplex_s",
    "make",
]


def make(
    params: ReportMakeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the report. ``details`` is the ``wgsextract.report/1`` document;
    ``outputs`` are the HTML (``report_html``), Markdown
    (``report_markdown``), JSON (``report_json``) and findings table
    (``findings_table``)."""
    from wgsextract_cli.commands.report.make import run_report

    return execute(params, run_report, progress=progress, cancel=cancel, check=check)


def diff(
    params: ReportDiffParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare two manifests. ``details`` is the ``wgsextract.delta/1``
    document; incompatible runs (other command, sample or build) fail with
    error codes ``delta_command_mismatch``, ``delta_sample_mismatch`` or
    ``delta_build_mismatch``, and a document that isn't a result manifest
    with ``unsupported_schema``. Reads only the two files."""
    from wgsextract_cli.commands.report.diff import run_delta

    return execute(params, run_delta, progress=progress, cancel=cancel, check=check)


def hirisplex_s(
    params: HirisPlexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a local calculator input CSV (output role ``hirisplex_s_csv``).

    Result details report missing/low-coverage markers and explain what a
    manual upload would share with Erasmus MC. Nothing is sent by this call.
    """
    from wgsextract_cli.commands.report.hirisplex import run_hirisplex

    return execute(params, run_hirisplex, progress=progress, cancel=cancel, check=check)
