from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataListParams,
    DataRecheckParams,
    DataRemoveParams,
    DataStatusParams,
)
from wgsextract_cli.cli._lazy import command_handler

cmd_data_list = command_handler("wgsextract_cli.commands.data", "cmd_data_list")
cmd_data_status = command_handler("wgsextract_cli.commands.data", "cmd_data_status")
cmd_data_get = command_handler("wgsextract_cli.commands.data", "cmd_data_get")
cmd_data_check = command_handler("wgsextract_cli.commands.data", "cmd_data_check")
cmd_data_remove = command_handler("wgsextract_cli.commands.data", "cmd_data_remove")
cmd_data_recheck = command_handler("wgsextract_cli.commands.data", "cmd_data_recheck")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "data", help="Annotation and analysis dataset management commands."
    )
    data_subs = parser.add_subparsers(dest="data_cmd", required=True)

    def add(
        name: str, cls: type[Params], func: object, help: str
    ) -> argparse.ArgumentParser:
        sub = data_subs.add_parser(name, parents=[base_parser], help=help)
        add_arguments(sub, cls, config_defaults=True)
        sub.set_defaults(func=func)
        return sub

    add(
        "list",
        DataListParams,
        cmd_data_list,
        "List all known managed datasets and their installed status.",
    )
    status = add(
        "status",
        DataStatusParams,
        cmd_data_status,
        "Report status of installed annotation and analysis datasets.",
    )
    status.add_argument(
        "--values",
        action="store_true",
        help="Compact values JSON for the GUI.",
    )
    add(
        "get",
        DataGetParams,
        cmd_data_get,
        "Download, build or import a managed annotation or analysis dataset.",
    )
    add(
        "check",
        DataCheckParams,
        cmd_data_check,
        "Verify an installed annotation or analysis dataset offline.",
    )
    add(
        "remove",
        DataRemoveParams,
        cmd_data_remove,
        "Remove an installed annotation or analysis dataset from the library.",
    )
    add(
        "recheck",
        DataRecheckParams,
        cmd_data_recheck,
        "Compare the resource releases result manifests recorded with the newest "
        "(--answers FILE or --online). Downloads and reruns nothing.",
    )
