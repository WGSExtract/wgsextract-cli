"""``workflow``: whole-sample workflows that chain other commands.

``run`` runs a BAM/CRAM's info and lineage steps, calls or takes its
VCFs, annotates them and keeps the significant variants; a batch file runs
it for many samples. ``batch`` writes such a
batch file from a folder of genomes."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.command_messages.analyze import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import check_confidence as check_confidence
from ._shared import confidence_depth_param as confidence_depth_param
from ._shared import confidence_gq_param as confidence_gq_param
from ._shared import dry_run_param as dry_run_param
from ._shared import force_steps_param as force_steps_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import restart_param as restart_param
from ._shared import threads_param as threads_param
from ._specs.workflow import ANALYZE_STEPS as ANALYZE_STEPS
from ._specs.workflow import WorkflowBatchParams as WorkflowBatchParams
from ._specs.workflow import WorkflowRunParams as WorkflowRunParams

__all__ = ["WorkflowBatchParams", "WorkflowRunParams", "batch", "run"]


def run(
    params: WorkflowRunParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Run the full-chain analysis (see ``WorkflowRunParams``)."""
    from wgsextract_cli.commands.workflow.run import run_comprehensive

    return execute(
        params, run_comprehensive, progress=progress, cancel=cancel, check=check
    )


def batch(
    params: WorkflowBatchParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a batch file from a folder (see ``WorkflowBatchParams``)."""
    from wgsextract_cli.commands.workflow.run import run_batch_gen

    return execute(params, run_batch_gen, progress=progress, cancel=cancel, check=check)
