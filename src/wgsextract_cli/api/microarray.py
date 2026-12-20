"""``microarray``: make, identify, compare, merge and liftover consumer
microarray (23andMe, AncestryDNA, ...) and AADR files."""

from __future__ import annotations

import argparse as argparse
from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.command_messages.microarray import CLI_HELP as CLI_HELP
from wgsextract_cli.core.microarray.quirks import MODES as MODES
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import depth_param as depth_param
from ._shared import input_param as input_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import table_format_param as table_format_param
from ._shared import threads_param as threads_param
from ._specs.microarray import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.microarray import MicroarrayCompareParams as MicroarrayCompareParams
from ._specs.microarray import MicroarrayIdentifyParams as MicroarrayIdentifyParams
from ._specs.microarray import MicroarrayLiftoverParams as MicroarrayLiftoverParams
from ._specs.microarray import MicroarrayMakeParams as MicroarrayMakeParams
from ._specs.microarray import MicroarrayMergeParams as MicroarrayMergeParams
from ._specs.microarray import MicroarrayToVcfParams as MicroarrayToVcfParams
from ._specs.microarray import _check_formats as _check_formats
from ._specs.microarray import _formats_type as _formats_type

__all__ = [
    "MicroarrayCompareParams",
    "MicroarrayIdentifyParams",
    "MicroarrayLiftoverParams",
    "MicroarrayMakeParams",
    "MicroarrayMergeParams",
    "MicroarrayToVcfParams",
    "to_vcf",
    "compare",
    "identify",
    "liftover",
    "make",
    "merge",
]


def make(
    params: MicroarrayMakeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Generate the microarray files; each output carries its marker tallies in ``metrics``."""
    from wgsextract_cli.commands.microarray.make import run_microarray

    return execute(
        params, run_microarray, progress=progress, cancel=cancel, check=check
    )


def identify(
    params: MicroarrayIdentifyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Identify a raw-data file's chip or (with ``detailed=True``) compute its
    full per-chromosome, reference-comparison, ploidy, and allele summary.
    ``details`` holds the candidates (and summary tables in detailed mode) and
    ``metrics`` the headline counts and rates."""
    from wgsextract_cli.commands.microarray.identify import run_chip

    return execute(params, run_chip, progress=progress, cancel=cancel, check=check)


def compare(
    params: MicroarrayCompareParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare two consumer microarray RAW files; writes mismatches TSV and optional HTML."""
    from wgsextract_cli.commands.microarray.compare import run_microarray_compare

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
    from wgsextract_cli.commands.microarray.merge import run_microarray_merge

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
    from wgsextract_cli.commands.microarray.liftover import run_microarray_liftover

    return execute(
        params, run_microarray_liftover, progress=progress, cancel=cancel, check=check
    )


def to_vcf(
    params: MicroarrayToVcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Export reference-checked SNP VCF, CSI and a site-audit TSV offline."""
    from wgsextract_cli.commands.microarray.to_vcf import run_microarray_to_vcf

    return execute(
        params, run_microarray_to_vcf, progress=progress, cancel=cancel, check=check
    )
