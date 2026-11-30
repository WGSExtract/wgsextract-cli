"""``repair``: fix the formatting errors in Family Tree DNA (FTDNA) files that
make standard tools reject them.

``ftdna_bam`` replaces the spaces in read names with ``:``; ``ftdna_vcf``
maps legacy FILTER expressions to declared IDs (docs/ftdna-vcf-repair.md). Each writes
``<input stem>_repaired.bam`` (or ``.vcf``) in ``outdir``, else beside the
input, or the ``output`` path. The result's metrics count the records read
(``records``) and changed (``repaired_records``). The CLI also repairs a
stream from stdin to stdout when ``--input`` is not given; the API reads and
writes files only."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._specs.repair import RepairFtdnaBamParams as RepairFtdnaBamParams
from ._specs.repair import RepairFtdnaVcfParams as RepairFtdnaVcfParams
from ._specs.repair import _output_param as _output_param
from ._specs.repair import _RepairParams as _RepairParams


def ftdna_bam(
    params: RepairFtdnaBamParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Repair an FTDNA BAM or CRAM's read names (see ``RepairFtdnaBamParams``)."""
    from wgsextract_cli.commands.repair import repair_bam_file

    return execute(
        params, repair_bam_file, progress=progress, cancel=cancel, check=check
    )


def ftdna_vcf(
    params: RepairFtdnaVcfParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Repair an FTDNA VCF's FILTER column (see ``RepairFtdnaVcfParams``)."""
    from wgsextract_cli.commands.repair import repair_vcf_file

    return execute(
        params, repair_vcf_file, progress=progress, cancel=cancel, check=check
    )


__all__ = [
    "RepairFtdnaBamParams",
    "RepairFtdnaVcfParams",
    "ftdna_bam",
    "ftdna_vcf",
]
