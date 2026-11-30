"""``methylation``: base modifications (5mC/5hmC) from long-read MM/ML tags.

``pileup`` runs ONT's modkit over a coordinate-sorted, indexed Nanopore or
PacBio BAM/CRAM whose reads carry MM/ML tags, against the reference they
were aligned to. It writes ``<input stem>.<context>.bedmethyl.gz`` (+ .tbi)
and a ``.methylation.tsv`` (or ``.parquet``) summary in ``outdir``, else
beside the input; with ``table_format="parquet"`` the sites are also written
as ``.bedmethyl.parquet``. The result's metrics give the platform, context
and, per modification, the sites, median coverage and weighted percentage
modified. modkit is optional (``pixi install -e modkit``) and unavailable on
Windows.
"""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.methylation_annotations import BUILDS as BUILDS
from wgsextract_cli.core.methylation_annotations import IMPRINTED_DMRS as IMPRINTED_DMRS
from wgsextract_cli.core.methylation_annotations import PRESETS as PRESETS
from wgsextract_cli.core.paths import absolute_path as absolute_path
from wgsextract_cli.core.paths import append_suffix as append_suffix
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.methylation import MethylationPileupParams as MethylationPileupParams
from ._specs.methylation import MethylationRegionsParams as MethylationRegionsParams


def pileup(
    params: MethylationPileupParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Tabulate base modifications (see ``MethylationPileupParams``)."""
    from wgsextract_cli.commands.methylation import run_pileup

    return execute(params, run_pileup, progress=progress, cancel=cancel, check=check)


def regions(
    params: MethylationRegionsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Summarize methylation over the selected build-matched regions."""
    from wgsextract_cli.commands.methylation_regions import run_regions

    return execute(params, run_regions, progress=progress, cancel=cancel, check=check)


__all__ = ["MethylationPileupParams", "MethylationRegionsParams", "pileup", "regions"]
