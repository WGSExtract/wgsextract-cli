"""Create and restore lossless, reference-free FASTQ archives."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import TYPE_CHECKING as TYPE_CHECKING

from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._specs.fastq import FastqArchiveParams as FastqArchiveParams
from ._specs.fastq import FastqRestoreParams as FastqRestoreParams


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


__all__ = ["FastqArchiveParams", "FastqRestoreParams", "archive", "restore"]
