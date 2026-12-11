"""``raw``: coordinate-preserving diploid consensus FASTA (``.dfna``) transforms."""

from __future__ import annotations

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.raw import RawCompareParams as RawCompareParams
from ._specs.raw import RawInfoParams as RawInfoParams
from ._specs.raw import RawPhaseParams as RawPhaseParams


def info(
    params: RawInfoParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Inspect a diploid consensus FASTA (``.dfna``/``.dfna.gz``)."""
    from wgsextract_cli.commands.raw_info import run_raw_info

    return execute(params, run_raw_info, progress=progress, cancel=cancel, check=check)


def compare(
    params: RawCompareParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare two ``.dfna`` files, or a ``.dfna`` and a microarray RAW file."""
    from wgsextract_cli.commands.raw_compare import run_raw_compare

    return execute(
        params, run_raw_compare, progress=progress, cancel=cancel, check=check
    )


def phase(
    params: RawPhaseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Phase a child ``.dfna`` into maternal and paternal haploid FASTAs."""
    from wgsextract_cli.commands.raw_phase import run_raw_phase

    return execute(params, run_raw_phase, progress=progress, cancel=cancel, check=check)
