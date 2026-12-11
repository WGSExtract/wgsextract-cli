"""``extract``: pull chromosomes, regions or unmapped reads out of a BAM/CRAM
into smaller BAM, VCF or FASTA files.

Outputs are named after the input (``sample.bam`` gives ``sample_Y.bam``) and
written to ``outdir``, else beside the input. Calling and consensus commands
(``region`` with a VCF or FASTA) need the matching reference; the others use it only to decode a CRAM."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.command_messages.extract import CLI_HELP as CLI_HELP
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError
from wgsextract_cli.core.y_contigs import Y_SCOPES as Y_SCOPES

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import memory_param as memory_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.extract import _GENE_DOC as _GENE_DOC
from ._specs.extract import _GENE_HELP as _GENE_HELP
from ._specs.extract import REGION_FORMATS as REGION_FORMATS
from ._specs.extract import REGION_TARGETS as REGION_TARGETS
from ._specs.extract import SHARED_CLI_HELP as SHARED_CLI_HELP
from ._specs.extract import ExtractRegionParams as ExtractRegionParams
from ._specs.extract import HirisPlexParams as HirisPlexParams
from ._specs.extract import _ExtractParams as _ExtractParams
from ._specs.extract import _y_scope_param as _y_scope_param
from ._specs.extract import _ybrowse_paths as _ybrowse_paths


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
    from wgsextract_cli.commands._extract_region import run_region

    return execute(params, run_region, progress=progress, cancel=cancel, check=check)


def hirisplex_s(
    params: HirisPlexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a local calculator input CSV (output role ``hirisplex_s_csv``).

    Result details report missing/low-coverage markers and explain what a
    manual upload would share with Erasmus MC. Nothing is sent by this call.
    """
    from wgsextract_cli.commands._extract_hirisplex import run_hirisplex

    return execute(params, run_hirisplex, progress=progress, cancel=cancel, check=check)


__all__ = [
    "HirisPlexParams",
    "ExtractRegionParams",
    "hirisplex_s",
    "region",
]
