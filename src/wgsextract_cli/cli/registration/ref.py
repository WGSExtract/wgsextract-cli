from __future__ import annotations

import argparse
from collections.abc import Callable

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import (
    RefCheckParams,
    RefGetParams,
    RefIndexParams,
    RefListParams,
    RefRemoveParams,
    RefStatusParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.ref import CLI_HELP

cmd_check = command_handler("wgsextract_cli.commands.ref.core_commands", "cmd_check")
cmd_get = command_handler("wgsextract_cli.commands.ref.library_commands", "cmd_get")
cmd_index = command_handler("wgsextract_cli.commands.ref.core_commands", "cmd_index")
cmd_list = command_handler("wgsextract_cli.commands.ref.core_commands", "cmd_list")
cmd_ref_status = command_handler("wgsextract_cli.commands.ref.status", "cmd_ref_status")
cmd_remove = command_handler(
    "wgsextract_cli.commands.ref.library_commands", "cmd_remove"
)
Handler = Callable[[argparse.Namespace], None]


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("ref", help="Reference Genome Management commands.")
    ref_subs = parser.add_subparsers(dest="ref_cmd", required=True)

    def add(
        name: str, cls: type[Params], func: Handler, help: str
    ) -> argparse.ArgumentParser:
        sub = ref_subs.add_parser(name, parents=[base_parser], help=help)
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
        return sub

    add("list", RefListParams, cmd_list, CLI_HELP["cmd_ref-list"])
    status = add(
        "status",
        RefStatusParams,
        cmd_ref_status,
        "Report reference library status.",
    )
    status.add_argument(
        "--values",
        action="store_true",
        help="Compact values JSON for the GUI.",
    )
    add("get", RefGetParams, cmd_get, CLI_HELP["cmd_ref-get"])
    add("check", RefCheckParams, cmd_check, CLI_HELP["cmd_ref-check"])
    add("index", RefIndexParams, cmd_index, CLI_HELP["cmd_ref-index"])
    add("remove", RefRemoveParams, cmd_remove, CLI_HELP["cmd_ref-remove"])
