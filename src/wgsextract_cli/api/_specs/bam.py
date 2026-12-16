"""Parameter declarations for the bam API and command runners."""

from __future__ import annotations

from dataclasses import MISSING, dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import mimalloc
from wgsextract_cli.core.messages import CLI_HELP

from .._params import Params, param
from .._shared import (
    input_param,
    outdir_param,
    ref_param,
    threads_param,
)

MIMALLOC_SETTINGS = mimalloc.SETTINGS

# SAM-spec @RG PL values.
UBAM_PLATFORMS = (
    "ILLUMINA",
    "DNBSEQ",
    "ELEMENT",
    "ULTIMA",
    "PACBIO",
    "ONT",
    "IONTORRENT",
    "LS454",
    "SOLID",
    "CAPILLARY",
)


_INPUT_DOC = "BAM or CRAM file."


_GENE_HELP = "Filter by Gene Name (e.g. BRCA1, KCNQ2)"


_GENE_DOC = (
    "A gene name (e.g. BRCA1) to limit the output to, looked up in the reference "
    "library's gene map (hg19/hg38 only); the region wins when both are set."
)


def _region_param() -> Any:
    return param(
        None,
        help=CLI_HELP["arg_region"],
        flags=("-r", "--region"),
        doc="Region (chrY:10000-20000), comma-separated regions, or a BED file "
        "to limit the output to.",
        may_name_file=True,
    )


def _gene_param() -> Any:
    return param(None, help=_GENE_HELP, doc=_GENE_DOC)


def _fastq_param(help: str, doc: str, required: bool) -> Any:
    """An output FASTQ: a bare name goes in outdir, a path is used as given."""
    return param(
        MISSING if required else None,
        help=help,
        doc=doc + " to write: a bare name goes in outdir, a path is used as given.",
        may_name_file=True,
    )


@dataclass(frozen=True, kw_only=True)
class _InputParams(Params):
    input: Path = input_param(_INPUT_DOC)


@dataclass(frozen=True, kw_only=True)
class _ConvertParams(_InputParams):
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()


@dataclass(frozen=True, kw_only=True)
class BamIdentifyParams(_InputParams):
    """Identify the reference the input was aligned to: the ``reference_md5_signature``
    metric is the MD5 of its sequence names and lengths. With ``header`` the
    full header is also printed."""

    COMMAND = "bam identify"

    ref: Path | None = ref_param()
    header: bool = param(
        False,
        help="Also print the full header (samtools view -H): its @HD, @SQ, @RG, "
        "@PG and @CO lines.",
        action="store_true",
    )
