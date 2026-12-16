"""``bam``: identify BAM/CRAM reference builds."""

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
from ._specs.bam import _ConvertParams as _ConvertParams
from ._specs.bam import _fastq_param as _fastq_param
from ._specs.bam import _gene_param as _gene_param
from ._specs.bam import _InputParams as _InputParams
from ._specs.bam import _region_param as _region_param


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


__all__ = [
    "BamIdentifyParams",
    "identify",
]
