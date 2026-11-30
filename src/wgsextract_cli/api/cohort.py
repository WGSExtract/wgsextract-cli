"""Local, callability-aware cohort summaries for research."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import outdir_param as outdir_param
from ._specs.cohort import CohortSummarizeParams as CohortSummarizeParams


def summarize(
    params: CohortSummarizeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a local allele-count table and a result manifest."""
    from wgsextract_cli.commands.cohort import run_summary

    return execute(params, run_summary, progress=progress, cancel=cancel, check=check)
