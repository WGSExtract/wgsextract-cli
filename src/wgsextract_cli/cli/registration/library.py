from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.library import (
    LibraryAddParams,
    LibraryExamplesGetParams,
    LibraryExamplesListParams,
    LibraryExamplesRemoveParams,
    LibraryFactsDetectSexParams,
    LibraryFactsSetParams,
    LibraryFactsShowParams,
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

_Subcommands = tuple[tuple[str, type[Params], str], ...]

_LIBRARY_SUBCOMMANDS: _Subcommands = (
    ("list", LibraryListParams, "run_list"),
    ("show", LibraryShowParams, "run_show"),
    ("scan", LibraryScanParams, "run_scan"),
    ("import", LibraryImportParams, "run_import"),
    ("add", LibraryAddParams, "run_add"),
    ("remove", LibraryRemoveParams, "run_remove"),
    ("set", LibrarySetParams, "run_set"),
    ("migrate", LibraryMigrateParams, "run_migrate"),
)

_FACTS_SUBCOMMANDS: _Subcommands = (
    ("show", LibraryFactsShowParams, "run_show"),
    ("set", LibraryFactsSetParams, "run_set"),
    ("unset", LibraryFactsUnsetParams, "run_unset"),
    ("detect-sex", LibraryFactsDetectSexParams, "run_detect_sex"),
)

_EXAMPLES_SUBCOMMANDS: _Subcommands = (
    ("list", LibraryExamplesListParams, "cmd_list"),
    ("get", LibraryExamplesGetParams, "cmd_get"),
    ("remove", LibraryExamplesRemoveParams, "cmd_remove"),
)


def _add_group(
    subs: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
    name: str,
) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    summary = CLI_HELP[f"cmd_library-{name}"]
    parser = subs.add_parser(
        name, parents=[base_parser], help=summary, description=summary
    )
    return parser.add_subparsers(dest=f"{name}_cmd", required=True)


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

    facts_subs = _add_group(subs, base_parser, "facts")
    for name, cls, impl in _FACTS_SUBCOMMANDS:
        sub = facts_subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_library-facts-{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(
            func=command_handler("wgsextract_cli.commands.library.facts", impl, cls)
        )

    examples_subs = _add_group(subs, base_parser, "examples")
    for name, cls, impl in _EXAMPLES_SUBCOMMANDS:
        sub = examples_subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_library-examples-{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(
            func=command_handler("wgsextract_cli.commands.library.examples", impl)
        )
