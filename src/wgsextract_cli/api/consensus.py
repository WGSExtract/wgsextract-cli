"""``consensus``: produce consensus sequences or reconstruct a gVCF."""

from __future__ import annotations

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.extract import ConsensusMtParams as ConsensusMtParams
from ._specs.raw import ConsensusDfastaParams as ConsensusDfastaParams
from ._specs.raw import ConsensusToGvcfParams as ConsensusToGvcfParams
from .vcf_specs.files import ConsensusApplyParams as ConsensusApplyParams


def mt(
    params: ConsensusMtParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the mitochondrial consensus FASTA (output role ``mt_fasta``)."""
    from wgsextract_cli.commands.extract import run_mito_fasta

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


def dfasta(
    params: ConsensusDfastaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a gVCF or VCF into a diploid consensus FASTA (``.dfna.gz``)."""
    from wgsextract_cli.commands.consensus.dfasta import run_to_fasta

    return execute(params, run_to_fasta, progress=progress, cancel=cancel, check=check)


def to_gvcf(
    params: ConsensusToGvcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a diploid consensus FASTA (``.dfna``/``.dfna.gz``) back into a gVCF."""
    from wgsextract_cli.commands.consensus.dfasta import run_from_fasta

    return execute(
        params, run_from_fasta, progress=progress, cancel=cancel, check=check
    )
