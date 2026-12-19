"""Parameters for offline point read evidence."""

from dataclasses import dataclass
from pathlib import Path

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
        help="Sample name; must match alignment SM tags.",
        sample_role="input_selector",
    )
    outdir: Path | None = outdir_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.alignment is None) == (self.gvcf is None):
            raise UsageError("Give exactly one of --alignment or --gvcf.")
        if self.alignment_reference is not None and self.alignment is None:
            raise UsageError("--alignment-reference requires --alignment.")
