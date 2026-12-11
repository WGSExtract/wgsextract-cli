"""Describe and merge a sample's FASTQs by lane, run and mate."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import TYPE_CHECKING as TYPE_CHECKING

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import threads_param as threads_param
from ._specs.fastq import FastqInfoParams as FastqInfoParams
from ._specs.fastq import FastqMergeParams as FastqMergeParams


def info(
    params: FastqInfoParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Describe the sample's FASTQs; ``details`` holds one entry per file
    (``files``) and the sample's totals. Writes nothing."""
    from wgsextract_cli.commands.fastq_info import run_fastq_info

    return execute(
        params, run_fastq_info, progress=progress, cancel=cancel, check=check
    )


def merge(
    params: FastqMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the merged FASTQs (roles ``fastq_r1``, ``fastq_r2``,
    ``fastq_interleaved`` or ``fastq``, each with its ``reads``)."""
    from wgsextract_cli.commands.fastq_sets import run_merge

    return execute(params, run_merge, progress=progress, cancel=cancel, check=check)


__all__ = [
    "FastqInfoParams",
    "FastqMergeParams",
    "info",
    "merge",
]
