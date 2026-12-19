"""``inspect``: inspect BAM/CRAM, FASTQ, VCF/gVCF/BCF, or dFASTA files, and
identify an alignment's reference build."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import table_format_param as table_format_param
from ._specs.inspect import InspectBuildParams as InspectBuildParams
from ._specs.inspect import InspectParams as InspectParams

__all__ = ["InspectBuildParams", "InspectParams", "build", "inspect"]


def inspect(
    params: InspectParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Inspect a BAM/CRAM, FASTQ, VCF/gVCF/BCF, or diploid consensus FASTA
    (``.dfna`` / ``.dfna.gz``) file.

    Auto-detects the format and returns the matching summary in ``details``
    and ``metrics``.
    """
    from wgsextract_cli.commands.inspect import run_inspect

    return execute(params, run_inspect, progress=progress, cancel=cancel, check=check)


def build(
    params: InspectBuildParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Identify the reference genome a BAM/CRAM was aligned to: the
    ``reference_md5_signature`` metric is the MD5 of its sequence names and
    lengths. With ``header``, the full SAM header is also returned in ``text``."""
    from wgsextract_cli.commands.reads.files import run_identify

    return execute(params, run_identify, progress=progress, cancel=cancel, check=check)
