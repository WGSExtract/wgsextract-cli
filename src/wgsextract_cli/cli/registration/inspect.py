from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.inspect import InspectBuildParams, InspectParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.info import CLI_HELP

cmd_inspect = command_handler("wgsextract_cli.commands.inspect", "cmd_inspect")
cmd_build = command_handler("wgsextract_cli.commands.reads.files", "cmd_build")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "inspect", parents=[base_parser], help=CLI_HELP["cmd_inspect"]
    )
    add_arguments(parser, InspectParams)
    parser.add_argument("--csv", action="store_true", help=CLI_HELP["arg_csv"])
    inspect_subs = parser.add_subparsers(dest="inspect_cmd", required=False)
    build_parser = inspect_subs.add_parser(
        "build",
        parents=[base_parser],
        help=CLI_HELP["cmd_inspect-build"],
    )
    add_arguments(build_parser, InspectBuildParams)
    build_parser.set_defaults(func=cmd_build)
    parser.set_defaults(func=cmd_inspect)
