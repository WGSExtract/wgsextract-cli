from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.report import ReportParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.report import CLI_HELP

CERTIFICATION = {
    "report": tested(
        "2026-11-25",
        "test_personal_report.py",
        "Report findings and limitations checked on fixture VCFs; not clinical validation.",
    ),
}

NEEDS = {
    "report": _n(SECONDS, scale=" from existing results", optional="curl"),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "report",
        parents=[base_parser],
        help=CLI_HELP["cmd_report"],
        description=CLI_HELP["cmd_report"],
    )
    add_arguments(parser, ReportParams)
    parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.report", "run_report", ReportParams
        )
    )
