from __future__ import annotations

import argparse
from functools import wraps

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.analyze import (
    AnalyzeBatchGenParams,
    AnalyzeComprehensiveParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    _CALL,
    HOURS,
    INSTANT,
    _n,
)
from wgsextract_cli.core.command_messages.analyze import CLI_HELP

CERTIFICATION = {
    "analyze comprehensive": tested(
        "2026-11-25",
        "test_analyze_comprehensive.py",
        "Fixture workflow checks; external backends are not all qualified.",
    ),
    "analyze batch-gen": tested(
        "2026-11-25",
        "test_analyze_batch.py",
        "Local batch generation with fixture inputs.",
    ),
}

NEEDS = {
    "analyze comprehensive": _n(HOURS, *_CALL, optional="bgzip"),
    "analyze batch-gen": _n(INSTANT),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("analyze", help=CLI_HELP["cmd_analyze"])
    analyze_subs = parser.add_subparsers(dest="analyze_cmd", required=True)
    comp_parser = analyze_subs.add_parser(
        "comprehensive", parents=[base_parser], help=CLI_HELP["cmd_comprehensive"]
    )
    add_arguments(comp_parser, AnalyzeComprehensiveParams)
    handler = command_handler(
        "wgsextract_cli.commands.analyze",
        "run_comprehensive",
        AnalyzeComprehensiveParams,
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

    comp_parser.set_defaults(func=run)
    gen_batch_parser = analyze_subs.add_parser(
        "batch-gen", parents=[base_parser], help=CLI_HELP["cmd_batch_gen"]
    )
    add_arguments(gen_batch_parser, AnalyzeBatchGenParams)
    gen_batch_parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.analyze", "run_batch_gen", AnalyzeBatchGenParams
        )
    )
