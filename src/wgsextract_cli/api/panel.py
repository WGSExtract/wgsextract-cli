"""``panel bed``: a gene list, preset or research panel as a BED of target regions, for
Nanopore adaptive sampling (MinKNOW) or any targeted analysis::

    res = api.panel.bed(api.PanelBedParams(presets=("pharmacogenes",)))
    bed = res.outputs[0].path

Genes are padded (default 100 kb each side), clipped to their contig and
merged by default. Set ``no_merge=True`` for exact RefSeq spans, optionally
with a seeded, unmasked control pool. No network calls.

``panel check``: validate a research panel file (``wgsextract.panel/1``, TOML
or JSON) and resolve its genes, without sample data::

    res = api.panel.check(api.PanelCheckParams(panel=Path("my_panel.toml")))
    res.details["groups"]
"""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from collections.abc import Mapping as Mapping
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.panel import BUILDS as BUILDS
from wgsextract_cli.core.panel_presets import PRESETS as PRESETS
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._specs.panel import PanelAuditParams as PanelAuditParams
from ._specs.panel import PanelBedParams as PanelBedParams
from ._specs.panel import PanelCheckParams as PanelCheckParams

__all__ = [
    "PanelAuditParams",
    "PanelBedParams",
    "PanelCheckParams",
    "audit",
    "bed",
    "check",
]


def bed(
    params: PanelBedParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the panel BED (output role ``panel_bed``). ``metrics`` hold the
    target count, bases and fraction of the genome."""
    from wgsextract_cli.commands.panel import run_panel_bed

    return execute(params, run_panel_bed, progress=progress, cancel=cancel, check=check)


def check(
    params: PanelCheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Validate the panel (``details["valid"]``, ``details["problems"]``) and
    resolve its genes; writes no files. An invalid panel fails with error code
    ``panel_invalid`` and keeps the problems in ``details``."""
    from wgsextract_cli.commands._panel_check import run_panel_check

    return execute(
        params, run_panel_check, progress=progress, cancel=cancel, check=check
    )


def audit(
    params: PanelAuditParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write research-only panel audit JSON and a variant table."""
    from wgsextract_cli.commands._panel_audit import run_panel_audit

    return execute(
        params, run_panel_audit, progress=progress, cancel=cancel, check=check
    )
