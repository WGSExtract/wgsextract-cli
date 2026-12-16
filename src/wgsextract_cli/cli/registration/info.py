from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.info import ChipParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.info import CLI_HELP

chip_handler = command_handler("wgsextract_cli.commands.info.chip", "run")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("info", help=CLI_HELP["cmd_info"])
    info_subs = parser.add_subparsers(dest="info_cmd", required=True)
    chip_parser = info_subs.add_parser(
        "chip", parents=[base_parser], help=CLI_HELP["cmd_info-chip"]
    )
    add_arguments(chip_parser, ChipParams)
    chip_parser.set_defaults(func=chip_handler)
