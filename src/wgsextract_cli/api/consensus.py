"""``consensus``: produce, compare, phase or reconstruct diploid consensus sequences."""

from __future__ import annotations

from wgsextract_cli.api._runtime import CancelToken, ProgressCallback, execute
from wgsextract_cli.api._specs.consensus import (
    ConsensusApplyParams as ConsensusApplyParams,
)
from wgsextract_cli.api._specs.consensus import (
    ConsensusCompareParams as ConsensusCompareParams,
)
from wgsextract_cli.api._specs.consensus import (
    ConsensusDfastaParams as ConsensusDfastaParams,
)
from wgsextract_cli.api._specs.consensus import (
    ConsensusHfastaParams as ConsensusHfastaParams,
)
from wgsextract_cli.api._specs.consensus import ConsensusMtParams as ConsensusMtParams
from wgsextract_cli.api._specs.consensus import (
    ConsensusPhaseParams as ConsensusPhaseParams,
)
from wgsextract_cli.api._specs.consensus import (
    ConsensusToGvcfParams as ConsensusToGvcfParams,
)
from wgsextract_cli.core.results import CommandResult



def mt(
    params: ConsensusMtParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the mitochondrial consensus FASTA (output role ``mt_fasta``)."""
    from wgsextract_cli.commands.consensus.mt import run_mito_fasta

    return execute(
        params, run_mito_fasta, progress=progress, cancel=cancel, check=check
    )


def apply(
    params: ConsensusApplyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Build the consensus (role ``consensus_fasta``, and ``liftover_chain`` with
    ``chain``)."""
    from wgsextract_cli.commands.consensus.apply import run_to_fasta

    return execute(params, run_to_fasta, progress=progress, cancel=cancel, check=check)


def cfasta(
    params: ConsensusCfastaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a gVCF or VCF into a consensus FASTA (``.cfa.gz``)."""
    from wgsextract_cli.commands.consensus.cfasta import run_to_fasta

    return execute(params, run_to_fasta, progress=progress, cancel=cancel, check=check)


def hfasta(
    params: ConsensusHfastaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Build a guaranteed-haploid consensus FASTA (``.hfna.gz``) for chrM or chrY."""
    from wgsextract_cli.commands.consensus.hfasta import run_hfasta

    return execute(params, run_hfasta, progress=progress, cancel=cancel, check=check)


def to_gvcf(
    params: ConsensusToGvcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a consensus FASTA (``.cfa``/``.cfa.gz``) back into a gVCF."""
    from wgsextract_cli.commands.consensus.cfasta import run_from_fasta

    return execute(
        params, run_from_fasta, progress=progress, cancel=cancel, check=check
    )


def compare(
    params: ConsensusCompareParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compare two ``.cfa`` files, or a ``.cfa`` and a microarray RAW file."""
    from wgsextract_cli.commands.consensus.compare import run_raw_compare

    return execute(
        params, run_raw_compare, progress=progress, cancel=cancel, check=check
    )


def phase(
    params: ConsensusPhaseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Phase a child ``.cfa`` into maternal and paternal haploid FASTAs."""
    from wgsextract_cli.commands.consensus.phase import run_raw_phase

    return execute(params, run_raw_phase, progress=progress, cancel=cancel, check=check)
