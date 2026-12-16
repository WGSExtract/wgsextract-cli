from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.bam import BamIdentifyParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.bam import CLI_HELP

cmd_identify = command_handler("wgsextract_cli.commands.bam", "cmd_identify")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("bam", help=CLI_HELP["cmd_bam_mgmt"])
    bam_subs = parser.add_subparsers(dest="bam_cmd", required=True)
    sub = bam_subs.add_parser(
        "identify", parents=[base_parser], help=CLI_HELP["cmd_bam-identify"]
    )
    add_arguments(sub, BamIdentifyParams)
    sub.set_defaults(func=cmd_identify)
