from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.raw import (
    RawCompareParams,
    RawInfoParams,
    RawPhaseParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._command_needs import MINUTES, SECONDS, _n
from wgsextract_cli.core.command_messages.raw import CLI_HELP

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
