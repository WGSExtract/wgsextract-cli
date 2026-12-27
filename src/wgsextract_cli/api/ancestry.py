"""``ancestry``: Ancestral Roots (Admixture), relatedness/kinship and runs of homozygosity."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.ancestry import _ROH_BUILDS as _ROH_BUILDS
from ._specs.ancestry import AncestryAdmixtureParams as AncestryAdmixtureParams
from ._specs.ancestry import AncestryRelateParams as AncestryRelateParams
from ._specs.ancestry import AncestryRohParams as AncestryRohParams


def admixture(
    params: AncestryAdmixtureParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Estimate HGDP+1KG reference mixture shares (output role ``ancestry_table``;
    ``details["levels"]`` holds the K=7 and K=12 components and 95% intervals)."""
    from wgsextract_cli.commands.ancestry.admixture import run_ancestry

    return execute(params, run_ancestry, progress=progress, cancel=cancel, check=check)


def relate(
    params: AncestryRelateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Sex, kinship and ancestry with somalier (output roles ``relate_samples``,
    ``relate_pairs``, ``somalier_report``, ``somalier_sketch``; with ``segments``
    also ``segments``, ``segment_blocks`` and ``segments_summary`` per pair)."""
    from wgsextract_cli.commands.ancestry.relate import run_relate

    return execute(params, run_relate, progress=progress, cancel=cancel, check=check)


def roh(
    params: AncestryRohParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Find runs of homozygosity with ``bcftools roh`` (output roles ``roh_tsv``,
    ``roh_json`` and ``roh_markers``)."""
    from wgsextract_cli.commands.ancestry.roh import run_roh

    return execute(params, run_roh, progress=progress, cancel=cancel, check=check)
