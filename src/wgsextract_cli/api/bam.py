"""``bam``: sort, index, convert, merge and unalign BAM/CRAM files.

Outputs are named after the input (``sample.bam`` gives ``sample_sorted.bam``)
and written to ``outdir``, else beside the input. A CRAM is read with the
matching reference: ``ref``, else the one the input's header names in the
reference library."""

from __future__ import annotations

from dataclasses import MISSING as MISSING
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.messages import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import memory_param as memory_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.bam import _GENE_DOC as _GENE_DOC
from ._specs.bam import _GENE_HELP as _GENE_HELP
from ._specs.bam import _INPUT_DOC as _INPUT_DOC
from ._specs.bam import MIMALLOC_SETTINGS as MIMALLOC_SETTINGS
from ._specs.bam import UBAM_PLATFORMS as UBAM_PLATFORMS
from ._specs.bam import BamIdentifyParams as BamIdentifyParams
from ._specs.bam import BamIndexParams as BamIndexParams
from ._specs.bam import BamMergeParams as BamMergeParams
from ._specs.bam import BamSortParams as BamSortParams
from ._specs.bam import BamToBamParams as BamToBamParams
from ._specs.bam import BamToCramParams as BamToCramParams
from ._specs.bam import BamToUbamParams as BamToUbamParams
from ._specs.bam import BamUnalignParams as BamUnalignParams
from ._specs.bam import BamUnindexParams as BamUnindexParams
from ._specs.bam import BamUnsortParams as BamUnsortParams
from ._specs.bam import _ConvertParams as _ConvertParams
from ._specs.bam import _fastq_param as _fastq_param
from ._specs.bam import _gene_param as _gene_param
from ._specs.bam import _InputParams as _InputParams
from ._specs.bam import _region_param as _region_param


def sort(
    params: BamSortParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Coordinate-sort and index (output role ``sorted_alignment``)."""
    from wgsextract_cli.commands.bam import run_sort

    return execute(params, run_sort, progress=progress, cancel=cancel, check=check)


def index(
    params: BamIndexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Index the input (output role ``alignment_index``)."""
    from wgsextract_cli.commands.bam import run_index

    return execute(params, run_index, progress=progress, cancel=cancel, check=check)


def unindex(
    params: BamUnindexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete the input's indexes (the ``removed_indexes`` metric counts them)."""
    from wgsextract_cli.commands.bam import run_unindex

    return execute(params, run_unindex, progress=progress, cancel=cancel, check=check)


def unsort(
    params: BamUnsortParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the copy marked unsorted (output role ``unsorted_alignment``)."""
    from wgsextract_cli.commands.bam import run_unsort

    return execute(params, run_unsort, progress=progress, cancel=cancel, check=check)


def to_cram(
    params: BamToCramParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert to CRAM (output role ``alignment``)."""
    from wgsextract_cli.commands.bam import run_to_cram

    return execute(params, run_to_cram, progress=progress, cancel=cancel, check=check)


def to_bam(
    params: BamToBamParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert to BAM (output role ``alignment``)."""
    from wgsextract_cli.commands.bam import run_to_bam

    return execute(params, run_to_bam, progress=progress, cancel=cancel, check=check)


def unalign(
    params: BamUnalignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write FASTQs (output roles ``fastq_r1``, ``fastq_r2`` and, with ``se``,
    ``fastq_single``; the ``read_groups`` metric counts the input's)."""
    from wgsextract_cli.commands.bam import run_unalign

    return execute(params, run_unalign, progress=progress, cancel=cancel, check=check)


def identify(
    params: BamIdentifyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Identify the reference (the ``reference_md5_signature`` metric)."""
    from wgsextract_cli.commands.bam import run_identify

    return execute(params, run_identify, progress=progress, cancel=cancel, check=check)


def merge(
    params: BamMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Merge the inputs (output role ``merged_alignment``; the
    ``merged_inputs`` metric counts them)."""
    from wgsextract_cli.commands._bam_merge import run_merge

    return execute(params, run_merge, progress=progress, cancel=cancel, check=check)


def to_ubam(
    params: BamToUbamParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the unaligned BAM (output role ``unaligned_bam``)."""
    from wgsextract_cli.commands._bam_ubam import run_to_ubam

    return execute(params, run_to_ubam, progress=progress, cancel=cancel, check=check)


__all__ = [
    "UBAM_PLATFORMS",
    "BamIdentifyParams",
    "BamIndexParams",
    "BamMergeParams",
    "BamSortParams",
    "BamToBamParams",
    "BamToCramParams",
    "BamToUbamParams",
    "BamUnalignParams",
    "BamUnindexParams",
    "BamUnsortParams",
    "identify",
    "index",
    "merge",
    "sort",
    "to_bam",
    "to_cram",
    "to_ubam",
    "unalign",
    "unindex",
    "unsort",
]
