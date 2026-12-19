"""Parameter declarations for reads extraction."""

from __future__ import annotations

from dataclasses import dataclass

# The generated constructor resolves inherited Path annotations in this module.
from pathlib import Path as Path

from wgsextract_cli.api._params import param
from wgsextract_cli.api._specs._extract_common import _ExtractParams, _y_scope_param
from wgsextract_cli.core.utils import UsageError

_GENE_HELP = "Filter by Gene Name (e.g. BRCA1, KCNQ2)"
_GENE_DOC = (
    "A gene name (e.g. BRCA1) to extract, looked up in the reference library's "
    "gene map (hg19/hg38 only); the region wins when both are set."
)


@dataclass(frozen=True, kw_only=True)
class ReadsExtractParams(_ExtractParams):
    """Extract reads from an alignment, keeping each preset's BAM filename
    and output role. With a coordinate region, BED or gene, write a sorted
    BAM with each read once. The unmapped preset can also export FASTQ."""

    COMMAND = "reads extract"

    poz: bool = param(
        False,
        help="Restrict Y reads to the bundled CombBED/McDonald/Poznik union "
        "(GRCh37, GRCh38 or T2T).",
        action="store_true",
    )
    y_scope: str = _y_scope_param()

    t2t: bool = param(
        False,
        help="Write the chrY and chrM reads on T2T CHM13 v2.0 (for yFull) as "
        "<input>_Y_MT_T2T.bam, realigning them to the library's T2T CHM13 v2.0 "
        "when the input is on another build",
        action="store_true",
    )

    fastq: bool = param(
        False,
        help="Also write paired, single-end and singleton unmapped FASTQs.",
        action="store_true",
    )

    region: str | None = param(
        None,
        help="mt, y, ymt (Y and mtDNA), unmapped, a coordinate region, a comma-separated list or a BED file.",
        flags=("-r", "--region"),
        doc="Preset: mt, y, ymt (Y and mtDNA), unmapped; or a region (chrY:10000-20000), comma-separated regions, or a BED file.",
        may_name_file=True,
    )
    literal_region: str | None = param(
        None,
        help="Region or BED name, never a preset (use instead of --region).",
        may_name_file=True,
    )
    gene: str | None = param(None, help=_GENE_HELP, doc=_GENE_DOC)

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.region and self.literal_region:
            raise UsageError("Use either --region or --literal-region, not both.")
        if not (self.region or self.literal_region or self.gene):
            raise UsageError("--region, --literal-region or --gene is required.")
        if self.poz and self.region != "y":
            raise UsageError("--poz requires --region y.")
        if self.fastq and self.region != "unmapped":
            raise UsageError("--fastq requires --region unmapped.")
        if self.t2t and self.region != "ymt":
            raise UsageError("--t2t requires --region ymt.")
        if self.y_scope != "primary" and (
            self.region not in ("y", "ymt") or self.poz or self.t2t
        ):
            raise UsageError(
                "--y-scope associated requires --region y or ymt without --poz or --t2t."
            )
