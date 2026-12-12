from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.extract import (
    ExtractRegionParams,
    HirisPlexParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    _SAM,
    HOURS,
    SECONDS,
    _n,
)
from wgsextract_cli.core.command_messages.extract import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "extract hirisplex-s": tested(
        "2026-12-09",
        "test_extract_hirisplex.py",
        "HIrisPlex-S allele counts and no-calls checked on synthetic inputs.",
    ),
    "extract region": tested(
        _REVIEWED,
        "test_extract_region.py",
        "Regional BAM and CRAM outputs checked on fixture alignments.",
    ),
}

NEEDS = {
    "extract hirisplex-s": _n(SECONDS, optional="bcftools bgzip samtools tabix"),
    "extract region": _n(HOURS, *_SAM, optional="bcftools bgzip tabix"),
}


cmd_hirisplex = command_handler("wgsextract_cli.commands._extract_hirisplex", "run")
cmd_region = command_handler("wgsextract_cli.commands.extract", "cmd_region")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "extract", help="Extract specific chromosomes or unmapped reads."
    )
    ext_subs = parser.add_subparsers(dest="ext_cmd", required=True)
    for name, cls, func in (
        ("region", ExtractRegionParams, cmd_region),
        ("hirisplex-s", HirisPlexParams, cmd_hirisplex),
    ):
        sub = ext_subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
