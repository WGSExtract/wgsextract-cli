"""Shared alignment extraction fields and Y-contig selection mechanics."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._shared import (
    input_param,
    memory_param,
    outdir_param,
    ref_param,
    threads_param,
)
from wgsextract_cli.core.y_contigs import Y_SCOPES


def _y_scope_param() -> Any:
    return param(
        "primary",
        help="Y contigs: primary (chrY only) or associated (also Y-associated contigs).",
        choices=Y_SCOPES,
        metavar="SCOPE",
    )


def _ybrowse_paths(enabled: bool) -> Iterator[tuple[str, Path]]:
    if enabled:
        from wgsextract_cli.core.ref_library.assets import resolve_reference_library

        yield "ybrowse", Path(resolve_reference_library()) / "ybrowse"


@dataclass(frozen=True, kw_only=True)
class _ExtractParams(Params):
    input: Path = input_param("BAM or CRAM to extract from.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()
