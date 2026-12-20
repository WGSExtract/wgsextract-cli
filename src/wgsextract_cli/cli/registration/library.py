from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.library import (
    LibraryAddParams,
    LibraryExamplesParams,
    LibraryFactsDetectSexParams,
    LibraryFactsParams,
    LibraryFactsSetParams,
    LibraryFactsUnsetParams,
    LibraryImportParams,
    LibraryListParams,
    LibraryMigrateParams,
    LibraryRemoveParams,
    LibraryScanParams,
    LibrarySetParams,
    LibraryShowParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.library import CLI_HELP

_LIBRARY_SUBCOMMANDS = (
    ("list", LibraryListParams, "run_list"),
    ("show", LibraryShowParams, "run_show"),
    ("scan", LibraryScanParams, "run_scan"),
    ("import", LibraryImportParams, "run_import"),
    ("add", LibraryAddParams, "run_add"),
    ("remove", LibraryRemoveParams, "run_remove"),
    ("set", LibrarySetParams, "run_set"),
    ("migrate", LibraryMigrateParams, "run_migrate"),
)

_FACTS_SUBCOMMANDS = (
    ("set", LibraryFactsSetParams, "run_set"),
    ("unset", LibraryFactsUnsetParams, "run_unset"),
    ("detect-sex", LibraryFactsDetectSexParams, "run_detect_sex"),
)


def _inherit_workspace(parser: argparse.ArgumentParser) -> None:
    """Without its own --workspace, a facts subcommand keeps the one given
    before it (`library facts --workspace DIR set ...`)."""
    for action in parser._actions:
        if action.dest == "workspace":
            action.default = argparse.SUPPRESS


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "library", parents=[base_parser], help=CLI_HELP["cmd_library"]
    )
    subs = parser.add_subparsers(dest="library_cmd", required=True)
    for name, cls, impl in _LIBRARY_SUBCOMMANDS:
        sub = subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_library-{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(
            func=command_handler("wgsextract_cli.commands.library.manage", impl, cls)
        )

    facts = subs.add_parser(
        "facts", parents=[base_parser], help=CLI_HELP["cmd_library-facts"]
    )
    add_arguments(facts, LibraryFactsParams)
    facts.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.library.facts", "run_show", LibraryFactsParams
        )
    )
    facts_subs = facts.add_subparsers(dest="facts_cmd", required=False)
    for facts_name, facts_cls, facts_impl in _FACTS_SUBCOMMANDS:
        sub = facts_subs.add_parser(
            facts_name,
            parents=[base_parser],
            help=CLI_HELP[f"cmd_library-facts-{facts_name}"],
        )
        add_arguments(sub, facts_cls)
        _inherit_workspace(sub)
        sub.set_defaults(
            func=command_handler(
                "wgsextract_cli.commands.library.facts", facts_impl, facts_cls
            )
        )

    examples = subs.add_parser(
        "examples", parents=[base_parser], help=CLI_HELP["cmd_library-examples"]
    )
    add_arguments(examples, LibraryExamplesParams)
    examples.set_defaults(
        func=command_handler("wgsextract_cli.commands.library.examples", "cmd_examples")
    )
