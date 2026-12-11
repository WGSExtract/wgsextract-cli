from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.bam import (
    BamIdentifyParams,
    BamToBamParams,
    BamToCramParams,
    BamToUbamParams,
    BamUnalignParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    _SAM,
    HOURS,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.bam import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "bam to-cram": tested(
        _REVIEWED,
        "test_cram_reference.py",
        "CRAM conversion and reference handling checked on fixtures.",
    ),
    "bam to-bam": tested(
        _REVIEWED,
        "test_bam_commands.py",
        "BAM conversion checked on fixture alignments.",
    ),
    "bam unalign": tested(
        _REVIEWED,
        "test_bam_unalign_paths.py",
        "FASTQ output checked on fixture alignments.",
    ),
    "bam identify": tested(
        _REVIEWED,
        "test_bam_commands.py",
        "Build identification checked on fixture alignments.",
    ),
    "bam to-ubam": tested(
        _REVIEWED,
        "test_bam_to_ubam.py",
        "Unmapped BAM conversion checked on fixture alignments.",
    ),
}

NEEDS = {
    "bam to-cram": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
    "bam to-bam": _n(HOURS, *_SAM, optional="bcftools sambamba"),
    "bam unalign": _n(HOURS, *_SAM, optional="bcftools"),
    "bam identify": _n(SECONDS, *_SAM, optional="bcftools", scale=""),
    "bam to-ubam": _n(HOURS, *_SAM, optional="bcftools"),
}


cmd_identify = command_handler("wgsextract_cli.commands.bam", "cmd_identify")
cmd_to_ubam = command_handler("wgsextract_cli.commands._bam_ubam", "cmd_to_ubam")
cmd_tobam = command_handler("wgsextract_cli.commands.bam", "cmd_tobam")
cmd_tocram = command_handler("wgsextract_cli.commands.bam", "cmd_tocram")
cmd_unalign = command_handler("wgsextract_cli.commands.bam", "cmd_unalign")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("bam", help=CLI_HELP["cmd_bam_mgmt"])
    bam_subs = parser.add_subparsers(dest="bam_cmd", required=True)
    for name, cls, func, help_key in (
        ("to-cram", BamToCramParams, cmd_tocram, "cmd_to-cram"),
        ("to-bam", BamToBamParams, cmd_tobam, "cmd_to-bam"),
        ("unalign", BamUnalignParams, cmd_unalign, "cmd_unalign"),
        ("identify", BamIdentifyParams, cmd_identify, "cmd_bam-identify"),
        ("to-ubam", BamToUbamParams, cmd_to_ubam, "cmd_bam-to-ubam"),
    ):
        sub = bam_subs.add_parser(name, parents=[base_parser], help=CLI_HELP[help_key])
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
