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


@dataclass(frozen=True, kw_only=True)
class ReadsBinQualityParams(Params):
    """Rewrite BAM, CRAM or FASTQ with fewer quality levels. Only QUAL changes;
    N-base qualities remain unchanged. This operation is lossy and refuses
    inputs with eight or fewer sampled quality levels."""

    COMMAND = "reads bin-quality"

    input: Path = input_param("Local BAM, CRAM or four-line FASTQ (plain/gzip/BGZF).")
    scheme: Literal["illumina8", "rta3"] = param(
        "illumina8", doc="Quality scheme (lossy).", choices=("illumina8", "rta3")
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
