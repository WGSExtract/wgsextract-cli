"""Parameters for offline point read evidence."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._shared import outdir_param
from wgsextract_cli.core.utils import UsageError


@dataclass(frozen=True, kw_only=True)
class VcfSiteEvidenceParams(Params):
    """Report conservative SNP evidence without assigning genotypes."""

    COMMAND = "vcf site-evidence"

    sites: Path = param(path="file", help="Single-base BED, 1-based TSV, or VCF sites.")
    alignment: Path | None = param(None, path="file", help="Indexed local BAM or CRAM.")
    gvcf: Path | None = param(
        None, path="file", help="Indexed same-sample gVCF instead of reads."
    )
    alignment_reference: Path | None = param(
        None,
        path="file",
        help="Exact indexed alignment FASTA (default: local library).",
    )
    sample: str | None = param(
        None,
        help="Select a gVCF sample, or check alignment SM tags.",
        sample_role="input_selector",
    )
    outdir: Path | None = outdir_param()

    @classmethod
    def output_directory_inputs(cls, values: Mapping[str, Any]) -> list[Any]:
        return [values.get("alignment") or values.get("gvcf")]

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.api._alignment_paths import alignment_implied_paths

        yield from super().implied_paths()
        yield from alignment_implied_paths(self.alignment, self.alignment_reference)

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.alignment is None) == (self.gvcf is None):
            raise UsageError("Give exactly one of --alignment or --gvcf.")
        if self.alignment_reference is not None and self.alignment is None:
            raise UsageError("--alignment-reference requires --alignment.")
