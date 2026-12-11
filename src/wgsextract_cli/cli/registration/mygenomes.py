from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.mygenomes import (
    MyGenomesAddParams,
    MyGenomesImportParams,
    MyGenomesListParams,
    MyGenomesMigrateParams,
    MyGenomesRemoveParams,
    MyGenomesScanParams,
    MyGenomesSetParams,
    MyGenomesShowParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import INSTANT, _n
from wgsextract_cli.commands._messages.mygenomes import CLI_HELP

_REVIEWED = "2026-12-03"
_SUBCOMMANDS = (
    ("list", MyGenomesListParams, "run_list", "Library listing checked."),
    ("show", MyGenomesShowParams, "run_show", "Entry file listing checked."),
    ("scan", MyGenomesScanParams, "run_scan", "Grouping of lab folders checked."),
    ("import", MyGenomesImportParams, "run_import", "Applying edited plans checked."),
    ("add", MyGenomesAddParams, "run_add", "Adding files and entries checked."),
    (
        "remove",
        MyGenomesRemoveParams,
        "run_remove",
        "Removing files and entries checked.",
    ),
    ("set", MyGenomesSetParams, "run_set", "Entry changes checked."),
    (
        "migrate",
        MyGenomesMigrateParams,
        "run_migrate",
        "One-time manifest and job-record migration checked.",
    ),
)
CERTIFICATION = {
    f"mygenomes {name}": tested(_REVIEWED, "test_mygenomes.py", note)
    for name, _cls, _impl, note in _SUBCOMMANDS
}
NEEDS = {f"mygenomes {name}": _n(INSTANT) for name, *_ in _SUBCOMMANDS}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "mygenomes", parents=[base_parser], help=CLI_HELP["cmd_mygenomes"]
    )
    subs = parser.add_subparsers(dest="mygenomes_cmd", required=True)
    for name, cls, impl, _note in _SUBCOMMANDS:
        sub = subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_mygenomes-{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(
            func=command_handler("wgsextract_cli.commands.mygenomes", impl, cls)
        )
