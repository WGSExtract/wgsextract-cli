"""``basecall``, ``align`` and ``realign``: turn Nanopore signal into reads,
and map reads to a reference as a sorted, indexed, duplicate-marked BAM or
CRAM.

Short reads go through bwa-mem2, bwa or bwa-mem3 and samblaster, long reads through
pbmm2 (PacBio) or minimap2, and Ultima reads through their own pipeline. The
output is named after the reads (``sample_R1.fastq.gz`` and
``sample_R2.fastq.gz`` give ``sample_aligned.bam``) and written to
``outdir``, else beside the reads."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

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
from ._specs.align import _FORMAT_DOC as _FORMAT_DOC
from ._specs.align import ALIGNERS as ALIGNERS
from ._specs.align import DORADO_MODELS as DORADO_MODELS
from ._specs.align import GPU_HELP as GPU_HELP
from ._specs.align import NATIVE_ALIGNER_SETTINGS as NATIVE_ALIGNER_SETTINGS
from ._specs.align import PLATFORMS as PLATFORMS
from ._specs.align import PRESETS as PRESETS
from ._specs.align import REALIGN_STEPS as REALIGN_STEPS
from ._specs.align import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.align import AlignParams as AlignParams
from ._specs.align import BasecallParams as BasecallParams
from ._specs.align import RealignParams as RealignParams
from ._specs.align import _dense_suffix_array_param as _dense_suffix_array_param
from ._specs.align import _fast_param as _fast_param
from ._specs.align import _native_aligners_param as _native_aligners_param
from ._specs.align import _output_profile_param as _output_profile_param
from ._specs.align import _prefer_native_gpu_param as _prefer_native_gpu_param


def basecall(
    params: BasecallParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Basecall POD5 signal into an unaligned BAM (output role
    ``unaligned_reads``); see ``BasecallParams``."""
    from wgsextract_cli.commands.basecall import run_basecall

    return execute(params, run_basecall, progress=progress, cancel=cancel, check=check)


def align(
    params: AlignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Align reads to a reference (see ``AlignParams``)."""
    from wgsextract_cli.commands.align import run_align

    return execute(params, run_align, progress=progress, cancel=cancel, check=check)


def realign(
    params: RealignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Re-align a BAM/CRAM to a reference (see ``RealignParams``)."""
    from wgsextract_cli.commands.realign import run_realign

    return execute(params, run_realign, progress=progress, cancel=cancel, check=check)
