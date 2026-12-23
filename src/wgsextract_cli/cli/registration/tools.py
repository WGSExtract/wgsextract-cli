from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.tools import (
    ToolsCheckParams,
    ToolsInstallParams,
    ToolsListParams,
    ToolsModelDeepvariantParams,
    ToolsNeedsParams,
    ToolsReadyParams,
    ToolsRemoveParams,
)
from wgsextract_cli.api._specs.tools_model_clair3_onnx import ToolsModelClair3OnnxParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.tools import CLI_HELP


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    tools_parser = subparsers.add_parser("tools", help=CLI_HELP["cmd_tools"])
    tools_subparsers = tools_parser.add_subparsers(dest="subcommand", required=True)

    def add(name: str, help_key: str, params: type[Params]) -> argparse.ArgumentParser:
        parser = tools_subparsers.add_parser(
            name, parents=[base_parser], help=CLI_HELP[help_key]
        )
        add_arguments(parser, params)
        return parser

    # Literal module and function names: CI's test selection reads them.
    add("check", "cmd_tools-check", ToolsCheckParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools._status",
            "run",
            ToolsCheckParams,
            debug="debug",
        )
    )
    add("list", "cmd_tools-list", ToolsListParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools._status", "run_list", ToolsListParams
        )
    )
    add("ready", "cmd_tools-ready", ToolsReadyParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands._readiness", "run_ready", ToolsReadyParams
        )
    )
    add("needs", "cmd_tools-needs", ToolsNeedsParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools.needs", "run_needs", ToolsNeedsParams
        )
    )
    add("install", "cmd_tools-install", ToolsInstallParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools._status", "run_install", ToolsInstallParams
        )
    )
    add("remove", "cmd_tools-remove", ToolsRemoveParams).set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools._status",
            "run_uninstall",
            ToolsRemoveParams,
        )
    )

    model = tools_subparsers.add_parser(
        "model",
        parents=[base_parser],
        help=CLI_HELP["cmd_tools-model"],
        description=CLI_HELP["cmd_tools-model"],
    )
    model_subs = model.add_subparsers(dest="model_cmd", required=True)
    clair3_onnx = model_subs.add_parser(
        "clair3-onnx",
        parents=[base_parser],
        help=CLI_HELP["cmd_tools-model-clair3-onnx"],
        description=CLI_HELP["cmd_tools-model-clair3-onnx"],
    )
    add_arguments(clair3_onnx, ToolsModelClair3OnnxParams)
    clair3_onnx.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools.model_clair3_onnx",
            "run_export",
            ToolsModelClair3OnnxParams,
        )
    )
    deepvariant = model_subs.add_parser(
        "deepvariant",
        parents=[base_parser],
        help=CLI_HELP["cmd_tools-model-deepvariant"],
        description=CLI_HELP["cmd_tools-model-deepvariant"],
    )
    add_arguments(deepvariant, ToolsModelDeepvariantParams)
    deepvariant.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.tools.model_deepvariant",
            "run_convert",
            ToolsModelDeepvariantParams,
        )
    )
