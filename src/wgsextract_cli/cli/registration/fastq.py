from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.fastq import (
    FastqArchiveParams,
    FastqInfoParams,
    FastqMergeParams,
    FastqRestoreParams,
    FastqSplitParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import HOURS, MINUTES, SECONDS, _n

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "fastq info": tested(
        "2026-12-01",
        "test_fastq_info.py",
        "Fixture FASTQ sets described: layout, mates, lanes, runs and read counts.",
    ),
    "fastq archive": tested(
        _REVIEWED,
        "test_fastq_archive.py",
        "Byte-preserving FASTQ archive round trips on fixtures.",
    ),
    "fastq restore": tested(
        _REVIEWED,
        "test_fastq_archive.py",
        "Archive integrity and byte-exact FASTQ restoration on fixtures.",
    ),
    "fastq merge": tested(
        "2026-11-29",
        "test_fastq_sets.py",
        "Per-lane and per-run fixture FASTQs merged and interleaved; reads checked.",
    ),
    "fastq split": tested(
        "2026-11-29",
        "test_fastq_sets.py",
        "Interleaved and mixed-run fixture FASTQs split by mate, lane and run.",
    ),
}

NEEDS = {
    "fastq info": _n(SECONDS, scale=" for a sample's FASTQs"),
    "fastq archive": _n(MINUTES),
    "fastq restore": _n(MINUTES),
    "fastq merge": _n(HOURS, "bgzip"),
    "fastq split": _n(HOURS, "bgzip"),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    fastq = subparsers.add_parser(
        "fastq",
        help="Describe a sample's FASTQs; archive and restore them without a "
        "reference; merge or split them by lane, run and mate.",
    )
    commands = fastq.add_subparsers(dest="fastq_cmd", required=True)
    # Literal module names: CI's test selector resolves each handler statically.
    for name, params, help_text, handler in (
        (
            "info",
            FastqInfoParams,
            "Describe a sample's FASTQs: layout, runs, reads, length, platform.",
            command_handler("wgsextract_cli.commands.fastq_info", "cmd_info"),
        ),
        (
            "archive",
            FastqArchiveParams,
            "Compress one or two FASTQ files into a byte-exact archive.",
            command_handler("wgsextract_cli.commands.fastq", "cmd_archive"),
        ),
        (
            "restore",
            FastqRestoreParams,
            "Restore and verify plain FASTQ bytes from an archive.",
            command_handler("wgsextract_cli.commands.fastq", "cmd_restore"),
        ),
        (
            "merge",
            FastqMergeParams,
            "Merge FASTQs across lanes or runs.",
            command_handler("wgsextract_cli.commands.fastq_sets", "cmd_merge"),
        ),
        (
            "split",
            FastqSplitParams,
            "Split a FASTQ by mate, lane or run.",
            command_handler("wgsextract_cli.commands.fastq_sets", "cmd_split"),
        ),
    ):
        sub = commands.add_parser(name, parents=[base_parser], help=help_text)
        add_arguments(sub, params)
        sub.set_defaults(func=handler)
