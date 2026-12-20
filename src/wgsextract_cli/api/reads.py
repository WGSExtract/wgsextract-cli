"""``reads``: basecall Nanopore signal, align and realign reads, and convert,
sort, index, merge, split, subset, repair and archive read files."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.api._specs.reads._alignment import (
    MIMALLOC_SETTINGS as MIMALLOC_SETTINGS,
)
from wgsextract_cli.api._specs.reads._alignment import UBAM_PLATFORMS as UBAM_PLATFORMS
from wgsextract_cli.api._specs.reads.bin_quality import (
    ReadsBinQualityParams as ReadsBinQualityParams,
)
from wgsextract_cli.api._specs.reads.extract import (
    ReadsExtractParams as ReadsExtractParams,
)
from wgsextract_cli.core.alignment.profiles import OUTPUT_PROFILES as OUTPUT_PROFILES
from wgsextract_cli.core.command_messages.align import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import dry_run_param as dry_run_param
from ._shared import force_steps_param as force_steps_param
from ._shared import input_param as input_param
from ._shared import memory_param as memory_param
from ._shared import no_gpu_memory_check_param as no_gpu_memory_check_param
from ._shared import no_preflight_param as no_preflight_param
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import restart_param as restart_param
from ._shared import threads_param as threads_param
from ._specs.reads import _FORMAT_DOC as _FORMAT_DOC
from ._specs.reads import ALIGNERS as ALIGNERS
from ._specs.reads import DORADO_MODELS as DORADO_MODELS
from ._specs.reads import GPU_HELP as GPU_HELP
from ._specs.reads import NATIVE_ALIGNER_SETTINGS as NATIVE_ALIGNER_SETTINGS
from ._specs.reads import PLATFORMS as PLATFORMS
from ._specs.reads import PRESETS as PRESETS
from ._specs.reads import READS_CONVERT_FORMATS as READS_CONVERT_FORMATS
from ._specs.reads import REALIGN_STEPS as REALIGN_STEPS
from ._specs.reads import REGION_FORMATS as REGION_FORMATS
from ._specs.reads import REGION_TARGETS as REGION_TARGETS
from ._specs.reads import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.reads import SPECIES as SPECIES
from ._specs.reads import ExtractRegionParams as ExtractRegionParams
from ._specs.reads import ReadsAlignParams as ReadsAlignParams
from ._specs.reads import ReadsArchiveParams as ReadsArchiveParams
from ._specs.reads import ReadsBasecallParams as ReadsBasecallParams
from ._specs.reads import ReadsConvertParams as ReadsConvertParams
from ._specs.reads import ReadsIndexParams as ReadsIndexParams
from ._specs.reads import ReadsMergeParams as ReadsMergeParams
from ._specs.reads import ReadsRealignParams as ReadsRealignParams
from ._specs.reads import ReadsRepairParams as ReadsRepairParams
from ._specs.reads import ReadsRestoreParams as ReadsRestoreParams
from ._specs.reads import ReadsSortParams as ReadsSortParams
from ._specs.reads import ReadsSplitParams as ReadsSplitParams
from ._specs.reads import ReadsSubsetParams as ReadsSubsetParams
from ._specs.reads import ReadsUnindexParams as ReadsUnindexParams
from ._specs.reads import ReadsUnsortParams as ReadsUnsortParams
from ._specs.reads import _dense_suffix_array_param as _dense_suffix_array_param
from ._specs.reads import _fast_param as _fast_param
from ._specs.reads import _native_aligners_param as _native_aligners_param
from ._specs.reads import _output_profile_param as _output_profile_param
from ._specs.reads import _prefer_native_gpu_param as _prefer_native_gpu_param


def align(
    params: ReadsAlignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Align reads to a reference (see ``ReadsAlignParams``)."""
    from wgsextract_cli.commands.reads.align import run_align

    return execute(params, run_align, progress=progress, cancel=cancel, check=check)


def realign(
    params: ReadsRealignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Re-align a BAM/CRAM to a reference (see ``ReadsRealignParams``)."""
    from wgsextract_cli.commands.reads.realign import run_realign

    return execute(params, run_realign, progress=progress, cancel=cancel, check=check)


def basecall(
    params: ReadsBasecallParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Basecall POD5 signal into an unaligned BAM (output role
    ``unaligned_reads``); see ``ReadsBasecallParams``."""
    from wgsextract_cli.commands.reads.basecall import run_basecall

    return execute(params, run_basecall, progress=progress, cancel=cancel, check=check)


def convert(
    params: ReadsConvertParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert reads to CRAM, BAM, FASTQ or unaligned BAM (see
    ``ReadsConvertParams``)."""
    from wgsextract_cli.commands.reads.files import run_convert

    return execute(params, run_convert, progress=progress, cancel=cancel, check=check)


def sort(
    params: ReadsSortParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Coordinate-sort and index (output role ``sorted_alignment``)."""
    from wgsextract_cli.commands.reads.files import run_sort

    return execute(params, run_sort, progress=progress, cancel=cancel, check=check)


def unsort(
    params: ReadsUnsortParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the name-sorted copy (output role ``unsorted_alignment``)."""
    from wgsextract_cli.commands.reads.files import run_unsort

    return execute(params, run_unsort, progress=progress, cancel=cancel, check=check)


def index(
    params: ReadsIndexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Index the input (output role ``alignment_index``)."""
    from wgsextract_cli.commands.reads.files import run_index

    return execute(params, run_index, progress=progress, cancel=cancel, check=check)


def unindex(
    params: ReadsUnindexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete the input's indexes (the ``removed_indexes`` metric counts them)."""
    from wgsextract_cli.commands.reads.files import run_unindex

    return execute(params, run_unindex, progress=progress, cancel=cancel, check=check)


def merge(
    params: ReadsMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Merge BAM/CRAM alignments (output role ``merged_alignment``; metric
    ``merged_inputs``) or a sample's FASTQs (roles ``fastq_r1``, ``fastq_r2``,
    ``fastq_interleaved`` or ``fastq``, each with its ``reads``)."""
    from wgsextract_cli.commands.reads._merge import run_merge

    return execute(params, run_merge, progress=progress, cancel=cancel, check=check)


def split(
    params: ReadsSplitParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write each part (role ``fastq_part``, with its ``reads``, ``run``,
    ``lane`` and ``mate``)."""
    from wgsextract_cli.commands.reads.fastq_sets import run_split

    return execute(params, run_split, progress=progress, cancel=cancel, check=check)


def extract(
    params: ReadsExtractParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Extract a preset or custom region (see ``ReadsExtractParams``)."""
    from wgsextract_cli.commands.reads.extract import run_reads_extract

    return execute(
        params, run_reads_extract, progress=progress, cancel=cancel, check=check
    )


def region(
    params: ExtractRegionParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Extract one region in each chosen format (output roles ``<t>_bam``,
    ``<t>_vcf`` and ``<t>_fasta``, ``<t>`` being ``mt``, ``y``, ``y_mt`` or
    ``autox``; the ``variants`` metric counts the VCF's calls)."""
    from wgsextract_cli.commands.reads.region import run_region

    return execute(params, run_region, progress=progress, cancel=cancel, check=check)


def subset(
    params: ReadsSubsetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Extract a random read subset or exome (WES) reads (output role
    ``subset_bam``)."""
    from wgsextract_cli.commands.reads.extract import run_bam_subset

    return execute(
        params, run_bam_subset, progress=progress, cancel=cancel, check=check
    )


def repair(
    params: ReadsRepairParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Repair spaces in FTDNA BAM/CRAM read names (output role ``alignment``)."""
    from wgsextract_cli.commands.reads.repair import repair_bam_file

    return execute(
        params, repair_bam_file, progress=progress, cancel=cancel, check=check
    )


def archive(
    params: ReadsArchiveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a new archive (output role ``fastq_archive``)."""
    from wgsextract_cli.commands.reads.fastq import run_archive

    return execute(params, run_archive, progress=progress, cancel=cancel, check=check)


def restore(
    params: ReadsRestoreParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Restore verified reads (output roles ``fastq_r1`` and ``fastq_r2``)."""
    from wgsextract_cli.commands.reads.fastq import run_restore

    return execute(params, run_restore, progress=progress, cancel=cancel, check=check)


def bin_quality(
    params: ReadsBinQualityParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Rewrite BAM, CRAM or FASTQ qualities using a lossy named scheme."""
    from wgsextract_cli.commands.reads.bin_quality import run_bin_quality

    return execute(
        params, run_bin_quality, progress=progress, cancel=cancel, check=check
    )
