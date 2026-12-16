from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.info import (
    CalculateCoverageParams,
    ChipParams,
    CoverageSampleParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.info import CLI_HELP
from wgsextract_cli.core.table_writer import table_format_type

run = command_handler("wgsextract_cli.commands.info.runner", "run")
chip_handler = command_handler("wgsextract_cli.commands.info.chip", "run")


def _inherit_format(parser: argparse.ArgumentParser) -> None:
    """Without its own --format, a coverage subcommand keeps the one given
    before it (`info --format parquet calculate-coverage`)."""
    for action in parser._actions:
        if action.dest == "table_format":
            action.default = argparse.SUPPRESS


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("info", help=CLI_HELP["cmd_info"])
    parser.add_argument("--csv", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--format",
        dest="table_format",
        type=table_format_type(),
        default=None,
        help=argparse.SUPPRESS,
    )
    info_subs = parser.add_subparsers(dest="info_cmd", required=True)
    calc_cov = info_subs.add_parser(
        "calculate-coverage",
        parents=[base_parser],
        help=CLI_HELP["cmd_calculate-coverage"],
    )
    add_arguments(calc_cov, CalculateCoverageParams)
    _inherit_format(calc_cov)
    calc_cov.add_argument(
        "--csv",
        action="store_true",
        default=argparse.SUPPRESS,
        help=CLI_HELP["arg_csv"],
    )
    calc_cov.set_defaults(func=run)
    samp_cov = info_subs.add_parser(
        "coverage-sample", parents=[base_parser], help=CLI_HELP["cmd_coverage-sample"]
    )
    add_arguments(samp_cov, CoverageSampleParams)
    _inherit_format(samp_cov)
    samp_cov.add_argument(
        "--csv",
        action="store_true",
        default=argparse.SUPPRESS,
        help=CLI_HELP["arg_csv"],
    )
    samp_cov.set_defaults(func=run)
    chip_parser = info_subs.add_parser(
        "chip", parents=[base_parser], help=CLI_HELP["cmd_info-chip"]
    )
    add_arguments(chip_parser, ChipParams)
    chip_parser.set_defaults(func=chip_handler)
