from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.lookup import LookupGeneParams, LookupVariantParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.core.command_messages.info import CLI_HELP as INFO_CLI_HELP

_GROUP_HELP = (
    "Inspect a sample's variants at an rsID, locus or gene, or summarise one gene."
)
_VARIANT_HELP = "Genotype and evidence at an rsID, locus or gene, with report findings."
gene_handler = command_handler("wgsextract_cli.commands.lookup.gene", "run")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("lookup", help=_GROUP_HELP)
    lookup_subs = parser.add_subparsers(dest="lookup_cmd", required=True)

    variant_parser = lookup_subs.add_parser(
        "variant",
        parents=[base_parser],
        help=_VARIANT_HELP,
        description=_VARIANT_HELP,
    )
    add_arguments(variant_parser, LookupVariantParams)
    variant_parser.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.lookup.variant", "run_lookup", LookupVariantParams
        )
    )

    gene_parser = lookup_subs.add_parser(
        "gene",
        parents=[base_parser],
        help=INFO_CLI_HELP["cmd_info-gene"],
        description=INFO_CLI_HELP["cmd_info-gene"],
    )
    add_arguments(gene_parser, LookupGeneParams)
    gene_parser.set_defaults(func=gene_handler)
