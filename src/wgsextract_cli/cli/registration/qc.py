from __future__ import annotations

import argparse
from typing import Any

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.qc import (
    FastpParams,
    FastqcParams,
    MultiqcParams,
    QcContaminationParams,
    QcCoverageParams,
    QcSegmentsParams,
    QcVcfParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.qc import CLI_HELP
from wgsextract_cli.core.command_messages.info import CLI_HELP as INFO_CLI_HELP

cmd_contamination = command_handler(
    "wgsextract_cli.commands.qc.contamination", "cmd_contamination"
)
cmd_segments = command_handler("wgsextract_cli.commands.qc.segments", "cmd_segments")
cmd_coverage = command_handler("wgsextract_cli.commands.qc.coverage", "cmd_coverage")
cmd_fastp = command_handler("wgsextract_cli.commands.qc.commands", "cmd_fastp")
cmd_fastqc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_fastqc")
cmd_multiqc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_multiqc")
cmd_vcf_qc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_vcf_qc")


def _post_parse_fastp(
    args: argparse.Namespace, _parser: argparse.ArgumentParser
) -> None:
    typed = set(getattr(args, "_explicit_dests", ()))
    args._explicit_read_pair = {"r1", "r2"}.issubset(typed)
    # Numeric-repeat families cannot be paired by inference. With --genome and
    # neither mate flag, a resolved numeric pair therefore has both mates saved.
    args._saved_read_pair = bool(getattr(args, "genome", None)) and not (
        {"r1", "r2"} & typed
    )


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("qc", help=CLI_HELP["cmd_qc"])
    qc_subs = parser.add_subparsers(dest="qc_cmd", required=True)
    commands: tuple[tuple[str, type[Params], Any, str], ...] = (
        (
            "segments",
            QcSegmentsParams,
            cmd_segments,
            "Find shared autosomal segments in two VCFs or microarray files.",
        ),
        ("coverage", QcCoverageParams, cmd_coverage, CLI_HELP["cmd_qc-coverage"]),
        ("fastp", FastpParams, cmd_fastp, CLI_HELP["cmd_fastp"]),
        ("fastqc", FastqcParams, cmd_fastqc, CLI_HELP["cmd_fastqc"]),
        (
            "multiqc",
            MultiqcParams,
            cmd_multiqc,
            "Combine existing FastQC reports, bcftools stats and WGS Extract result manifests into one local HTML report, or write only custom-content files with --metrics-only.",
        ),
        ("vcf", QcVcfParams, cmd_vcf_qc, CLI_HELP["cmd_vcf-qc"]),
        (
            "contamination",
            QcContaminationParams,
            cmd_contamination,
            CLI_HELP["cmd_qc-contamination"],
        ),
    )
    for name, cls, func, help_text in commands:
        sub = qc_subs.add_parser(name, parents=[base_parser], help=help_text)
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
        if cls is FastpParams:
            sub.set_defaults(_post_parse=_post_parse_fastp)
        if cls is QcCoverageParams:
            sub.add_argument(
                "--csv", action="store_true", help=INFO_CLI_HELP["arg_csv"]
            )
        if cls is QcVcfParams:
            sub.set_defaults(_one_vcf_input=True)  # see dispatch
