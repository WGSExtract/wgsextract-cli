from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.info import (
    ChipParams,
    InfoParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.info_routing import route_info
from wgsextract_cli.core.command_messages.info import CLI_HELP

run = command_handler("wgsextract_cli.commands.info.runner", "run")
chip_handler = command_handler("wgsextract_cli.commands.info.chip", "run")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "info", parents=[base_parser], help=CLI_HELP["cmd_info"]
    )
    add_arguments(parser, InfoParams)
    parser.add_argument("--csv", action="store_true", help=CLI_HELP["arg_csv"])
    info_subs = parser.add_subparsers(dest="info_cmd", required=False)
    chip_parser = info_subs.add_parser(
        "chip", parents=[base_parser], help=CLI_HELP["cmd_info-chip"]
    )
    add_arguments(chip_parser, ChipParams)
    chip_parser.set_defaults(func=chip_handler)
    parser.set_defaults(func=run, _post_parse=route_info)
