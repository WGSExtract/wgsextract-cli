"""``raw``: coordinate-preserving diploid consensus FASTA (``.dfna``) transforms."""

from __future__ import annotations

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.raw import RawCompareParams as RawCompareParams
from ._specs.raw import RawFromFastaParams as RawFromFastaParams
from ._specs.raw import RawInfoParams as RawInfoParams
from ._specs.raw import RawPhaseParams as RawPhaseParams
from ._specs.raw import RawToFastaParams as RawToFastaParams


def to_fasta(
    params: RawToFastaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a gVCF or VCF into a diploid consensus FASTA (``.dfna.gz``)."""
    from wgsextract_cli.commands.raw_consensus import run_to_fasta

    return execute(params, run_to_fasta, progress=progress, cancel=cancel, check=check)


def from_fasta(
    params: RawFromFastaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a diploid consensus FASTA (``.dfna``/``.dfna.gz``) back into a gVCF."""
    from wgsextract_cli.commands.raw_consensus import run_from_fasta

    return execute(
        params, run_from_fasta, progress=progress, cancel=cancel, check=check
    )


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
