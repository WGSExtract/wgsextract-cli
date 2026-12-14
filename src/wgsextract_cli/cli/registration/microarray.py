from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.microarray import (
    MicroarrayCompareParams,
    MicroarrayLiftoverParams,
    MicroarrayMergeParams,
    MicroarrayParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._command_needs import (
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.core.command_messages.microarray import CLI_HELP

NEEDS = {
    "microarray": _n(MINUTES, "bcftools", "bgzip", "samtools", "tabix"),
    "microarray compare": _n(SECONDS, scale=" for two raw-data files"),
    "microarray merge": _n(SECONDS, scale=" for 2-10 raw-data files"),
    "microarray liftover": _n(SECONDS, scale=" for one raw-data file"),
}


run = command_handler("wgsextract_cli.commands.microarray", "run")
compare_handler = command_handler("wgsextract_cli.commands.microarray_compare", "run")
merge_handler = command_handler("wgsextract_cli.commands.microarray_merge", "run")
liftover_handler = command_handler("wgsextract_cli.commands.microarray_liftover", "run")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "microarray",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray"],
        formatter_class=argparse.RawTextHelpFormatter,
    )
    add_arguments(parser, MicroarrayParams)
    microarray_subs = parser.add_subparsers(dest="microarray_cmd", required=False)
    compare_parser = microarray_subs.add_parser(
        "compare",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-compare"],
    )
    add_arguments(compare_parser, MicroarrayCompareParams)
    compare_parser.set_defaults(func=compare_handler)
    merge_parser = microarray_subs.add_parser(
        "merge",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-merge"],
    )
    add_arguments(merge_parser, MicroarrayMergeParams)
    merge_parser.set_defaults(func=merge_handler)
    liftover_parser = microarray_subs.add_parser(
        "liftover",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-liftover"],
    )
    add_arguments(liftover_parser, MicroarrayLiftoverParams)
    liftover_parser.set_defaults(func=liftover_handler)
    parser.set_defaults(func=run)
