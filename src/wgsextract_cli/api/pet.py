"""``pet-align``: align a dog's or cat's reads and call its variants.

The reads are aligned with bwa-mem2 or bwa (as ``align`` does) to the
species' reference, then ``bcftools mpileup | call`` writes the variants.
The outputs, ``<reads stem>_<species>.bam`` (or ``.cram``) and
``<reads stem>_<species>.vcf.gz``, go to ``outdir``, else beside the reads."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.messages import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import memory_param as memory_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.pet import SPECIES as SPECIES
from ._specs.pet import PetAlignParams as PetAlignParams


def align(
    params: PetAlignParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Align a pet's reads and call its variants (see ``PetAlignParams``)."""
    from wgsextract_cli.commands.pet import run_pet

    return execute(params, run_pet, progress=progress, cancel=cancel, check=check)
