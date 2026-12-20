from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.report import (
    HirisPlexParams,
    ReportDiffParams,
    ReportMakeParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.report import CLI_HELP
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP

_GROUP_HELP = (
    "Summarise a sample's results in one local report, or compare two reports."
)
_DIFF_HELP = (
    "Compare two runs' result manifests: findings added, removed or "
    "reclassified, changed releases, failed sections."
)


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("report", help=_GROUP_HELP)
    report_subs = parser.add_subparsers(dest="report_cmd", required=True)

    make_parser = report_subs.add_parser(
        "make",
        parents=[base_parser],
        help=CLI_HELP["cmd_report"],
        description=CLI_HELP["cmd_report"],
    )
    add_arguments(make_parser, ReportMakeParams)
    make_parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.report.make", "run_report", ReportMakeParams
        )
    )

    diff_parser = report_subs.add_parser(
        "diff",
        parents=[base_parser],
        help=_DIFF_HELP,
        description=_DIFF_HELP
        + " Timestamps, ordering and file paths are ignored; reads only the two"
        " manifests and makes no network request. See docs/recheck-and-delta.md.",
    )
    add_arguments(diff_parser, ReportDiffParams)
    diff_parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.report.diff", "run_delta", ReportDiffParams
        )
    )

    hirisplex_parser = report_subs.add_parser(
        "hirisplex-s",
        parents=[base_parser],
        help=EXTRACT_HELP["cmd_hirisplex-s"],
    )
    add_arguments(hirisplex_parser, HirisPlexParams)
    hirisplex_parser.set_defaults(
        func=command_handler("wgsextract_cli.commands.report.hirisplex", "run")
    )
