"""``microarray``: consumer microarray (23andMe, AncestryDNA, ...) and AADR
files generated from a BAM/CRAM or VCF."""

from __future__ import annotations

import argparse as argparse
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.command_messages.microarray import CLI_HELP as CLI_HELP
from wgsextract_cli.core.microarray.quirks import MODES as MODES
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import depth_param as depth_param
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import table_format_param as table_format_param
from ._shared import threads_param as threads_param
from ._specs.microarray import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.microarray import MicroarrayCompareParams as MicroarrayCompareParams
from ._specs.microarray import MicroarrayLiftoverParams as MicroarrayLiftoverParams
from ._specs.microarray import MicroarrayMergeParams as MicroarrayMergeParams
from ._specs.microarray import MicroarrayParams as MicroarrayParams
from ._specs.microarray import _check_formats as _check_formats
from ._specs.microarray import _formats_type as _formats_type


def generate(
    params: MicroarrayParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Generate the microarray files; each output carries its marker tallies in ``metrics``."""
    from wgsextract_cli.commands.microarray import run_microarray

    return execute(
        params, run_microarray, progress=progress, cancel=cancel, check=check
    )


def compare(
    params: MicroarrayCompareParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare two consumer microarray RAW files; writes mismatches TSV and optional HTML."""
    from wgsextract_cli.commands.microarray_compare import run_microarray_compare

    return execute(
        params, run_microarray_compare, progress=progress, cancel=cancel, check=check
    )


def merge(
    params: MicroarrayMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Merge 2-10 consumer microarray RAW files into a superkit and optional vendor formats."""
    from wgsextract_cli.commands.microarray_merge import run_microarray_merge

    return execute(
        params, run_microarray_merge, progress=progress, cancel=cancel, check=check
    )


def liftover(
    params: MicroarrayLiftoverParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Lift one consumer microarray RAW file to another reference build."""
    from wgsextract_cli.commands.microarray_liftover import run_microarray_liftover

    return execute(
        params, run_microarray_liftover, progress=progress, cancel=cancel, check=check
    )
