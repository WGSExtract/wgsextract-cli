"""Parameter declarations for the repair API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._params import Params, param
from .._shared import input_param, outdir_param, ref_param


def _output_param(kind: str, extension: str) -> Any:
    return param(
        None,
        help=f"Output repaired {kind} path. Defaults to "
        f"<outdir>/<input>_repaired{extension}.",
        doc=f"Repaired {kind} to write (default: "
        f"<outdir>/<input stem>_repaired{extension}); not the input itself.",
        path="file",
    )


class _RepairParams(Params):
    output: Path | None

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class RepairFtdnaBamParams(_RepairParams):
    """Copy an FTDNA BAM or CRAM to a BAM whose read names have no spaces
    (``FTDNA read 7`` becomes ``FTDNA:read:7``), so GATK and other tools
    accept it. A CRAM is decoded with ``ref``, else the reference it names."""

    COMMAND = "repair ftdna-bam"

    input: Path = input_param("The FTDNA BAM or CRAM to repair.")
    output: Path | None = _output_param("BAM", ".bam")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()


@dataclass(frozen=True, kw_only=True)
class RepairFtdnaVcfParams(_RepairParams):
    """Copy an FTDNA VCF (plain, gzipped or BCF) to a plain VCF whose FILTER
    IDs are all declared, so bcftools and VEP accept it. Legacy expressions
    become IDs that keep their meaning (``DP=1`` becomes ``DP1``, ``QUAL=12``
    ``Q40``); ones it can't interpret become ``FTDNA_UNKNOWN`` with a
    warning. Failed calls never become PASS, and the original expressions
    are kept in ``INFO/FTDNA_FILTER``. See docs/ftdna-vcf-repair.md."""

    COMMAND = "repair ftdna-vcf"

    input: Path = input_param("The FTDNA VCF, .vcf.gz or BCF to repair.")
    output: Path | None = _output_param("VCF", ".vcf")
    outdir: Path | None = outdir_param()
