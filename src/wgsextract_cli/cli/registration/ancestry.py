from __future__ import annotations

import argparse
from typing import Any

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.ancestry import (
    AncestryAdmixtureParams,
    AncestryRelateParams,
    AncestryRohParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._command_needs import MINUTES, _n
from wgsextract_cli.commands._messages.ancestry import CLI_HELP

NEEDS = {
    "ancestry admixture": _n(MINUTES, "samtools", optional="bcftools"),
    "ancestry relate": _n(
        MINUTES, "bcftools", "samtools", "somalier", optional="bgzip tabix"
    ),
    "ancestry roh": _n(MINUTES, "bcftools", "bgzip", "tabix"),
}

cmd_admixture = command_handler(
    "wgsextract_cli.commands.ancestry.admixture", "cmd_ancestry"
)
cmd_relate = command_handler("wgsextract_cli.commands.ancestry", "cmd_relate")
cmd_roh = command_handler("wgsextract_cli.commands.ancestry.roh", "cmd_roh")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("ancestry", help=CLI_HELP["cmd_ancestry"])
    subs = parser.add_subparsers(dest="ancestry_cmd", required=True)
    commands: tuple[tuple[str, type[Params], Any, str], ...] = (
        (
            "admixture",
            AncestryAdmixtureParams,
            cmd_admixture,
            CLI_HELP["cmd_ancestry-admixture"],
        ),
        (
            "relate",
            AncestryRelateParams,
            cmd_relate,
            CLI_HELP["cmd_ancestry-relate"],
        ),
        ("roh", AncestryRohParams, cmd_roh, CLI_HELP["cmd_ancestry-roh"]),
    )
    for name, cls, func, help_text in commands:
        sub = subs.add_parser(name, parents=[base_parser], help=help_text)
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
