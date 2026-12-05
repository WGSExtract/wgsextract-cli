"""Parameter declarations for the score API and command runners."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.utils import UsageError

from .._network import DownloadParams
from .._params import param
from .._shared import input_param, outdir_param


@dataclass(frozen=True, kw_only=True)
class ScorePgsParams(DownloadParams):
    """Score one sample's VCF on the specified build. Explicit calls and
    reference blocks are supported; a variants-only VCF needs a matching
    confident BED and reference FASTA to infer absent reference calls.
    Custom scoring files take precedence over Catalog selection.
    """

    COMMAND = "score pgs"

    input: Path = input_param("Single-sample VCF/gVCF, or choose --sample.")
    build: Literal["GRCh37", "GRCh38"] = param(
        help="Input/scoring coordinate build (must match).",
        choices=("GRCh37", "GRCh38"),
    )
    pgs_id: str | None = param(
        None,
        help="Catalog PGS ID; uncurated IDs carry a warning.",
        exclusive="selection",
    )
    pgs_ids: tuple[str, ...] = param(
        (),
        help="Catalog PGS IDs to score together.",
        metavar="PGS_ID",
        exclusive="selection",
    )
    trait: str | None = param(
        None, help="Curated trait (see docs/pgs.md).", exclusive="selection"
    )
    scoring_file: Path | None = param(
        None,
        help="Own scoring TSV[.gz], overriding Catalog selection.",
        path="file",
        config_key="pgs_scoring_file",
    )
    sample: str | None = param(
        None,
        help="VCF sample name (required for multi-sample files).",
        sample_role="input_selector",
    )
    plink2_check: bool = param(
        False,
        help="Cross-check the matched-set sum with installed plink2 (no imputation).",
        action="store_true",
    )
    keep_ambiguous: bool | None = param(
        None,
        help="Keep A/T and C/G SNPs only if their forward strand was independently verified.",
        action="boolean_optional",
        config_key="pgs_keep_ambiguous",
    )
    confident_bed: Path | None = param(
        None,
        help="Same-sample/build confident BED: absent SNPs within it are reference calls (needs --ref).",
        path="file",
    )
    ref: Path | None = param(
        None,
        help="Indexed reference FASTA, for confident BED/gVCF reference calls.",
        path="file",
        shared=True,
        config_key="reference_fasta",
    )
    min_match: float | None = param(
        None,
        help="Minimum matched fraction for percentile eligibility (default 0.75).",
        config_key="pgs_min_match",
        minimum=0,
    )
    outdir: Path | None = outdir_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.pgs_id and not re.fullmatch(r"PGS[0-9]{6}", self.pgs_id):
            raise UsageError("--pgs-id must look like PGS000018.")
        if self.pgs_id and self.trait:
            raise UsageError("Choose --pgs-id or --trait, not both.")
        if self.pgs_ids:
            if self.pgs_id or self.trait:
                raise UsageError("Use --pgs-ids without --pgs-id or --trait.")
            if any(not re.fullmatch(r"PGS[0-9]{6}", pgs_id) for pgs_id in self.pgs_ids):
                raise UsageError("Each --pgs-ids entry must look like PGS000018.")
            if len(set(self.pgs_ids)) != len(self.pgs_ids):
                raise UsageError("--pgs-ids must not contain duplicates.")
        if self.min_match is not None and (
            not math.isfinite(self.min_match) or not 0 <= self.min_match <= 1
        ):
            raise UsageError("--min-match must be a fraction between 0 and 1.")

    def write_folders(self) -> Iterator[Path]:
        # A calibrated score downloads its references into the library.
        if self.build != "GRCh38":
            return
        from wgsextract_cli.core import ancestry_reference, pgs_reference
        from wgsextract_cli.core.paths import expand_path

        from .._params import with_config_defaults

        ref = with_config_defaults(self).ref
        ref_path = expand_path(ref) if ref else None
        yield pgs_reference.folder(pgs_reference.library_for(ref_path))
        yield ancestry_reference.folder(ancestry_reference.library_for(ref_path))
