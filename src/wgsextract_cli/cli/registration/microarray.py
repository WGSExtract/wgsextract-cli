from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.microarray import (
    MicroarrayCompareParams,
    MicroarrayIdentifyParams,
    MicroarrayLiftoverParams,
    MicroarrayMakeParams,
    MicroarrayMergeParams,
    MicroarrayToVcfParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.microarray import CLI_HELP

make_handler = command_handler("wgsextract_cli.commands.microarray.make", "run")
identify_handler = command_handler("wgsextract_cli.commands.microarray.identify", "run")
compare_handler = command_handler("wgsextract_cli.commands.microarray.compare", "run")
merge_handler = command_handler("wgsextract_cli.commands.microarray.merge", "run")
liftover_handler = command_handler("wgsextract_cli.commands.microarray.liftover", "run")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "microarray",
        help=CLI_HELP["cmd_microarray"],
    )
    microarray_subs = parser.add_subparsers(dest="microarray_cmd", required=True)
    make_parser = microarray_subs.add_parser(
        "make",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-make"],
        formatter_class=argparse.RawTextHelpFormatter,
    )
    add_arguments(make_parser, MicroarrayMakeParams)
    make_parser.set_defaults(func=make_handler)
    identify_parser = microarray_subs.add_parser(
        "identify",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-identify"],
    )
    add_arguments(identify_parser, MicroarrayIdentifyParams)
    identify_parser.set_defaults(func=identify_handler)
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

    to_vcf_parser = microarray_subs.add_parser(
        "to-vcf",
        parents=[base_parser],
        help=CLI_HELP["cmd_microarray-to-vcf"],
    )
    add_arguments(to_vcf_parser, MicroarrayToVcfParams)
    to_vcf_parser.set_defaults(
        func=command_handler("wgsextract_cli.commands.microarray.to_vcf", "run")
    )
