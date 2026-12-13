from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.fastq import (
    FastqInfoParams,
    FastqMergeParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._command_needs import HOURS, SECONDS, _n

NEEDS = {
    "fastq info": _n(SECONDS, scale=" for a sample's FASTQs"),
    "fastq merge": _n(HOURS, "bgzip"),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    fastq = subparsers.add_parser(
        "fastq",
        help="Describe a sample's FASTQs or merge them by lane, run and mate.",
    )
    commands = fastq.add_subparsers(dest="fastq_cmd", required=True)
    # Literal module names: CI's test selector resolves each handler statically.
    for name, params, help_text, handler in (
        (
            "info",
            FastqInfoParams,
            "Describe a sample's FASTQs: layout, runs, reads, length, platform.",
            command_handler("wgsextract_cli.commands.fastq_info", "cmd_info"),
        ),
        (
            "merge",
            FastqMergeParams,
            "Merge FASTQs across lanes or runs.",
            command_handler("wgsextract_cli.commands.fastq_sets", "cmd_merge"),
        ),
    ):
        sub = commands.add_parser(name, parents=[base_parser], help=help_text)
        add_arguments(sub, params)
        sub.set_defaults(func=handler)
