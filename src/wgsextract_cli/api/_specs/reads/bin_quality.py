"""Parameters for opt-in, lossy read-quality binning."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._shared import (
    input_param,
    outdir_param,
    ref_param,
    threads_param,
)
from wgsextract_cli.core.fastq_reads import is_fastq_path
from wgsextract_cli.core.quality_binning import resolve_bins
from wgsextract_cli.core.utils import UsageError


@dataclass(frozen=True, kw_only=True)
class ReadsBinQualityParams(Params):
    """Rewrite BAM, CRAM or FASTQ with fewer quality levels. Only QUAL changes;
    N-base qualities remain unchanged. This operation is lossy and refuses
    inputs with eight or fewer sampled quality levels in at least 10,000 bases."""

    COMMAND = "reads bin-quality"

    input: Path = input_param(
        "Local BAM, CRAM or Phred+33 four-line FASTQ (plain/gzip/BGZF)."
    )
    scheme: Literal["illumina8", "rta3"] | None = param(
        None,
        help="Quality preset (lossy; default: illumina8).",
        choices=("illumina8", "rta3"),
    )
    bins: str | None = param(
        None,
        help="Custom Q0–93 LOW-HIGH=VALUE ranges; mutually exclusive with --scheme.",
    )
    input_r2: Path | None = param(None, doc="Matching mate FASTQ input.", path="file")
    output: Path | None = param(
        None, doc="New output; FASTQ writes BGZF.", path="file", writes=True
    )
    output_r2: Path | None = param(
        None, doc="New mate FASTQ output.", path="file", writes=True
    )
    outdir: Path | None = outdir_param()
    ref: Path | None = ref_param()
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        resolve_bins(self.scheme, self.bins)
        fastq = is_fastq_path(self.input)
        suffix = self.input.suffix.lower()
        for option, output in (
            ("--output", self.output),
            ("--output-r2", self.output_r2),
        ):
            if output is None:
                continue
            if fastq and not is_fastq_path(output):
                raise UsageError(
                    f"{option} must use a FASTQ suffix (.fastq/.fq, optionally .gz/.bgz/.bgzf)."
                )
            if (
                not fastq
                and suffix in (".bam", ".cram")
                and output.suffix.lower() != suffix
            ):
                raise UsageError(
                    f"{option} must end in {suffix} to match the input format."
                )
