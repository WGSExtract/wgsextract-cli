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
from wgsextract_cli.commands.fastq_info import run_fastq_info
from wgsextract_cli.commands.info.runner import run_info
from wgsextract_cli.commands.vcf.info import run_vcf_info
from wgsextract_cli.core.input_kinds import detect_input_kind, input_kind
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_inspect(params: InspectParams, *, as_csv: bool = False) -> None:
    """Auto-detect the input file format and dispatch to the matching inspector."""
    verify_paths_exist({"--input": str(params.input)})
    kind = input_kind(params.input)
    validate_inspect_kind(params.input, kind)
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
    elif kind == "dfasta":
        from wgsextract_cli.commands.raw_info import run_raw_info

        run_raw_info(params)


_inspect_handler = cli_handler(InspectParams, run_inspect, as_csv="csv")


def cmd_inspect(args: argparse.Namespace) -> None:
    """CLI handler of ``inspect``: reject explicit incompatible flags, then run."""
    source = getattr(args, "input", None)
    if source:
        kind = detect_input_kind(source)
        validate_inspect_kind(Path(source), kind)
        if kind in ("alignment", "fastq", "vcf", "dfasta"):
            shown = Path(source).name
            label = _KIND_LABELS[kind]
            typed: set[str] = getattr(args, "_explicit_dests", set())
            if getattr(args, "csv", False) and kind != "alignment":
                raise UsageError(
                    f"--csv applies only to BAM/CRAM inspection; {shown} is {label}."
                )
            if "cache" in typed and kind != "alignment":
                raise UsageError(
                    f"--cache/--no-cache applies only to BAM/CRAM inspection; "
                    f"{shown} is {label}."
                )
            if "html" in typed and kind != "dfasta":
                raise UsageError(
                    f"--html/--no-html applies only to dFASTA (.dfna) inspection; "
                    f"{shown} is {label}."
                )
    _inspect_handler(args)
