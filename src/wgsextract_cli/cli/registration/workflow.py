from __future__ import annotations

import argparse
from functools import wraps

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.workflow import (
    WorkflowBatchParams,
    WorkflowRunParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.analyze import CLI_HELP


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("workflow", help=CLI_HELP["cmd_analyze"])
    workflow_subs = parser.add_subparsers(dest="workflow_cmd", required=True)
    run_parser = workflow_subs.add_parser(
        "run", parents=[base_parser], help=CLI_HELP["cmd_comprehensive"]
    )
    add_arguments(run_parser, WorkflowRunParams)
    handler = command_handler(
        "wgsextract_cli.commands.workflow.run",
        "run_comprehensive",
        WorkflowRunParams,
        debug="debug",
        keep_awake="keep_awake",
        input_from_config="_analyze_input_from_config",
    )

    @wraps(handler)
    def run(args: argparse.Namespace) -> None:
        explicit = getattr(args, "_explicit_dests", None)
        args._analyze_input_from_config = explicit is not None and explicit.isdisjoint(
            {"input", "genome"}
        )
        handler(args)

    run_parser.set_defaults(func=run)
    batch_parser = workflow_subs.add_parser(
        "batch", parents=[base_parser], help=CLI_HELP["cmd_batch_gen"]
    )
    add_arguments(batch_parser, WorkflowBatchParams)
    batch_parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.workflow.run", "run_batch_gen", WorkflowBatchParams
        )
    )
