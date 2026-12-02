"""Create and restore lossless, reference-free FASTQ archives, and merge or
split a sample's FASTQs by lane, run and mate."""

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
from ._specs.fastq import FastqArchiveParams as FastqArchiveParams
from ._specs.fastq import FastqInfoParams as FastqInfoParams
from ._specs.fastq import FastqMergeParams as FastqMergeParams
from ._specs.fastq import FastqRestoreParams as FastqRestoreParams
from ._specs.fastq import FastqSplitParams as FastqSplitParams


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


def split(
    params: FastqSplitParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write each part (role ``fastq_part``, with its ``reads``, ``run``,
    ``lane`` and ``mate``)."""
    from wgsextract_cli.commands.fastq_sets import run_split

    return execute(params, run_split, progress=progress, cancel=cancel, check=check)


def archive(
    params: FastqArchiveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a new archive (output role ``fastq_archive``)."""
    from wgsextract_cli.commands.fastq import run_archive

    return execute(params, run_archive, progress=progress, cancel=cancel, check=check)


def restore(
    params: FastqRestoreParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Restore verified reads (output roles ``fastq_r1`` and ``fastq_r2``)."""
    from wgsextract_cli.commands.fastq import run_restore

    return execute(params, run_restore, progress=progress, cancel=cancel, check=check)


__all__ = [
    "FastqArchiveParams",
    "FastqInfoParams",
    "FastqMergeParams",
    "FastqRestoreParams",
    "FastqSplitParams",
    "archive",
    "info",
    "merge",
    "restore",
    "split",
]
