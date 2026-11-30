from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.repair import (
    RepairFtdnaBamParams,
    RepairFtdnaVcfParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    _SAM,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.repair import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "repair ftdna-bam": tested(
        _REVIEWED, "test_repair_ftdna.py", "BAM repair checked on fixture records."
    ),
    "repair ftdna-vcf": tested(
        _REVIEWED, "test_repair_ftdna.py", "VCF repair checked on fixture records."
    ),
}

NEEDS = {
    "repair ftdna-bam": _n(MINUTES, *_SAM, optional="bcftools"),
    "repair ftdna-vcf": _n(SECONDS, optional="bcftools", scale=""),
}


repair_bam = command_handler("wgsextract_cli.commands.repair", "repair_bam")
repair_vcf = command_handler("wgsextract_cli.commands.repair", "repair_vcf")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "repair", help="Repair formatting violations in FTDNA files."
    )
    repair_subs = parser.add_subparsers(dest="repair_cmd", required=True)
    bam_parser = repair_subs.add_parser(
        "ftdna-bam", parents=[base_parser], help=CLI_HELP["cmd_repair-ftdna-bam"]
    )
    add_arguments(bam_parser, RepairFtdnaBamParams)
    bam_parser.set_defaults(func=repair_bam)
    vcf_parser = repair_subs.add_parser(
        "ftdna-vcf", parents=[base_parser], help=CLI_HELP["cmd_repair-ftdna-vcf"]
    )
    add_arguments(vcf_parser, RepairFtdnaVcfParams)
    vcf_parser.set_defaults(func=repair_vcf)
