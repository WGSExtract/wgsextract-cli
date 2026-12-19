"""Parameter declarations for calling API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import param
from wgsextract_cli.api._specs._extract_common import (
    _ExtractParams,
    _y_scope_param,
    _ybrowse_paths,
)
from wgsextract_cli.core.utils import UsageError


@dataclass(frozen=True, kw_only=True)
class CallMtParams(_ExtractParams):
    """Mitochondrial variants as ``<input>_MT.vcf.gz``, called haploid."""

    COMMAND = "call mt"


@dataclass(frozen=True, kw_only=True)
class CallYParams(_ExtractParams):
    """Y-chromosome variants as ``<input>_Y.vcf.gz``, called haploid.
    ``y_scope="associated"`` also calls the reference's Y-associated contigs,
    writing ``<input>_Y_associated.vcf.gz``. ``ybrowse`` instead calls the
    installed primary-Y SNP targets as ``<input>_Y_ybrowse.vcf.gz``."""

    COMMAND = "call y"

    ybrowse: bool = param(
        False,
        help="Call installed, allele-annotated yBrowse SNP targets (GRCh38, or "
        "GRCh37 after data get ybrowse --grch37; no downloads).",
        action="store_true",
    )
    y_scope: str = _y_scope_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.ybrowse and self.y_scope != "primary":
            raise UsageError("--ybrowse cannot be used with --y-scope associated.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from _ybrowse_paths(self.ybrowse)
