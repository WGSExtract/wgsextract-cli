"""Inputs and per-VCF outcomes for comprehensive analysis."""

from dataclasses import dataclass, field
from typing import TypedDict


@dataclass(frozen=True, kw_only=True)
class AnalyzeJob:
    """One run or batch member, with paths as strings."""

    input: str | None = None
    entry: str | None = None
    vcf_inputs: tuple[str, ...] | None = None
    sample: str | None = None
    sample_bindings: dict[str, str] = field(default_factory=dict)
    ref: str | None = None
    outdir: str | None = None
    threads: int | None = None
    batch: str | None = None
    skip_calling: bool = False
    confidence_depth: tuple[float, float] | None = None
    confidence_gq: tuple[float, float] | None = None
    restart: bool = False
    force_steps: tuple[str, ...] | None = None
    dry_run: bool = False
    debug: bool = False
    keep_awake: bool | None = None
    input_from_config: bool = False
    # A batch's sample: the configured batch file and VCFs don't apply.
    batch_sample: bool = False


class AnalyzeResult(TypedDict):
    type: str
    input: str
    output: str
    count: int
