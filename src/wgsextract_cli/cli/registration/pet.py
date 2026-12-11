from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.pet import PetAlignParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    HOURS,
    _n,
)
from wgsextract_cli.commands._messages.pet import CLI_HELP

CERTIFICATION = {
    "pet-align": tested(
        "2026-11-25",
        "test_pet_align.py",
        "Paired-end processing checked on fixture FASTQs.",
    ),
}

NEEDS = {
    "pet-align": _n(
        HOURS, "bcftools", "bwa", "samtools", optional="bwa-mem2 sambamba samblaster"
    ),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "pet-align", parents=[base_parser], help=CLI_HELP["cmd_pet-align"]
    )
    add_arguments(parser, PetAlignParams)
    parser.set_defaults(
        func=command_handler("wgsextract_cli.commands.pet", "run_pet", PetAlignParams)
    )
