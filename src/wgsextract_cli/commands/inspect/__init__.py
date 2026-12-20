"""``inspect``: polymorphic file inspection for BAM/CRAM, FASTQ, VCF/gVCF/BCF,
and diploid consensus FASTA (.dfna) files, plus ``inspect build``."""

from __future__ import annotations

import argparse
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.inspect import (
    _KIND_LABELS,
    InspectParams,
    validate_inspect_kind,
)
from wgsextract_cli.commands.inspect.fastq import run_fastq_info
from wgsextract_cli.commands.inspect.runner import run_info
from wgsextract_cli.commands.vcf.info import run_vcf_info
from wgsextract_cli.core.input_kinds import detect_input_kind, input_kind
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_inspect(params: InspectParams, *, as_csv: bool = False) -> None:
    """Auto-detect the input file format and dispatch to the matching inspector."""
    verify_paths_exist({"--input": str(params.input)})
    kind = input_kind(params.input)
    validate_inspect_kind(params.input, kind)
    params._validate_format_flags(kind)
    if as_csv and kind != "alignment":
        raise UsageError(
            f"--csv applies only to BAM/CRAM inspection; "
            f"{params.input.name} is {_KIND_LABELS[kind]}."
        )
    if kind == "alignment":
        run_info(params, as_csv=as_csv)
    elif kind == "fastq":
        run_fastq_info(params)
    elif kind == "vcf":
        run_vcf_info(params)
    elif kind in ("dfasta", "hfasta"):
        from wgsextract_cli.commands.inspect.dfasta import run_raw_info

        run_raw_info(params)
    result = current_result()
    result.add_metrics(inspect_kind=kind)
    if isinstance(result.details, dict):
        result.details.setdefault("inspect_kind", kind)


_inspect_handler = cli_handler(InspectParams, run_inspect, as_csv="csv")


def cmd_inspect(args: argparse.Namespace) -> None:
    """CLI handler of ``inspect``: reject CLI-only --csv on non-alignments, then run."""
    source = getattr(args, "input", None)
    if source and getattr(args, "csv", False):
        kind = detect_input_kind(source)
        validate_inspect_kind(Path(source), kind)
        if kind in ("fastq", "vcf", "dfasta", "hfasta"):
            raise UsageError(
                f"--csv applies only to BAM/CRAM inspection; "
                f"{Path(source).name} is {_KIND_LABELS[kind]}."
            )
    _inspect_handler(args)
