"""``info``: what a BAM/CRAM is (build, sequencer, sex, depth) and its coverage;
``info gene``: one gene's transcripts, variants and coverage;
``info chip``: which microarray chip a raw-data file came from."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.command_messages.info import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import table_format_param as table_format_param
from ._specs.info import _ALIGNMENT as _ALIGNMENT
from ._specs.info import _TABLES as _TABLES
from ._specs.info import GENE_EXPORTS as GENE_EXPORTS
from ._specs.info import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.info import CalculateCoverageParams as CalculateCoverageParams
from ._specs.info import ChipParams as ChipParams
from ._specs.info import CoverageSampleParams as CoverageSampleParams
from ._specs.info import InfoGeneParams as InfoGeneParams
from ._specs.info import InfoParams as InfoParams


def info(
    params: InfoParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Describe a BAM/CRAM.

    ``details`` holds the metrics (``ref_model_str``, ``gender``,
    ``sequencer``, ``avg_read_len``, ``metrics``, ...); ``metrics`` holds the
    headline numbers.
    """
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def gene(
    params: InfoGeneParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Summarise one gene from local data.

    ``details`` is the ``wgsextract.gene/1`` document: ``gene`` (span),
    ``transcripts``, ``variants`` (rows with the page ``filters`` they pass),
    ``coverage`` (gene, bins and exons against ``threshold``) and
    ``notices`` naming the command that provides what is missing.
    """
    from wgsextract_cli.commands.info.gene import run_gene

    return execute(params, run_gene, progress=progress, cancel=cancel, check=check)


def calculate_coverage(
    params: CalculateCoverageParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Exact coverage; outputs the coverage table (or the depth-bins TSV)."""
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def coverage_sample(
    params: CoverageSampleParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Sampled coverage estimate; outputs the coverage table."""
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def chip(
    params: ChipParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Identify a raw-data file's chip or (with ``detailed=True``) compute its
    full per-chromosome, reference-comparison, ploidy, and allele summary.
    ``details`` holds the candidates (and summary tables in detailed mode) and
    ``metrics`` the headline counts and rates."""
    from wgsextract_cli.commands.info.chip import run_chip

    return execute(params, run_chip, progress=progress, cancel=cancel, check=check)
