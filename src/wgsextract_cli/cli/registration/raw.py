from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.raw import (
    RawCompareParams,
    RawInfoParams,
    RawPhaseParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import MINUTES, SECONDS, _n
from wgsextract_cli.core.command_messages.raw import CLI_HELP

CERTIFICATION = {
    "raw info": tested(
        "2026-12-07",
        "test_raw_dfasta_info.py",
        "Fast header/index summary and detailed per-contig composition, sex inference, integrity checks, and M5 verification checked on synthetic .dfna and .dfna.gz files.",
    ),
    "raw compare": tested(
        "2026-12-07",
        "test_raw_dfasta_compare.py",
        "Pairwise dFASTA-vs-dFASTA (SNVs, deletions, insertion contigs, regions) and dFASTA-vs-microarray concordance and mismatch reporting checked on synthetic fixtures.",
    ),
    "raw phase": tested(
        "2026-12-07",
        "test_raw_dfasta_phase.py",
        "Mendelian trio and duo phasing of child .dfna into maternal and paternal .hfna.gz across autosomes, deletions, insertion contigs, chrM, chrY, and male chrX.",
    ),
}

NEEDS = {
    "raw info": _n(SECONDS, scale=" (minutes with --detailed on whole genomes)"),
    "raw compare": _n(SECONDS, scale=" (minutes for two whole-genome .dfna files)"),
    "raw phase": _n(MINUTES, "bgzip", "samtools"),
}

cmd_info = command_handler("wgsextract_cli.commands.raw_info", "cmd_info")
cmd_compare = command_handler("wgsextract_cli.commands.raw_compare", "cmd_compare")
cmd_phase = command_handler("wgsextract_cli.commands.raw_phase", "cmd_phase")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "raw",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw"],
    )
    subs = parser.add_subparsers(dest="raw_cmd", required=True)

    info_parser = subs.add_parser(
        "info",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-info"],
    )
    add_arguments(info_parser, RawInfoParams)
    info_parser.set_defaults(func=cmd_info)

    compare_parser = subs.add_parser(
        "compare",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-compare"],
    )
    add_arguments(compare_parser, RawCompareParams)
    compare_parser.set_defaults(func=cmd_compare)

    phase_parser = subs.add_parser(
        "phase",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-phase"],
    )
    add_arguments(phase_parser, RawPhaseParams)
    phase_parser.set_defaults(func=cmd_phase)
