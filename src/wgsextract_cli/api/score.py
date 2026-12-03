"""Local polygenic sums, with explicit missingness and research-only labels.

Curated GRCh38 scores also get an ancestry-adjusted percentile against the
HGDP+1KG reference (docs/pgs.md), or a reason it is withheld.
"""

from __future__ import annotations

import math as math
import re as re
from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Literal as Literal

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._network import DownloadParams as DownloadParams
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._specs.score import ScorePgsParams as ScorePgsParams


def pgs(
    params: ScorePgsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compute an additive score without imputing missing genotypes."""
    from wgsextract_cli.commands.score import run_pgs

    return execute(params, run_pgs, progress=progress, cancel=cancel, check=check)


__all__ = ["ScorePgsParams", "pgs"]
