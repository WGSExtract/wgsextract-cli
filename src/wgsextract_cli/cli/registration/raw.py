from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.raw import (
    RawCompareParams,
    RawFromFastaParams,
    RawInfoParams,
    RawPhaseParams,
    RawToFastaParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import MINUTES, SECONDS, _n
from wgsextract_cli.core.command_messages.raw import CLI_HELP

CERTIFICATION = {
    "raw to-fasta": tested(
        "2026-11-30",
        "test_raw_diploid_fasta.py",
        "gVCF-to-.dfna conversion covering IUPAC het SNVs, BDHV het deletions, homozygous deletions, insertion contigs, ref-N vs unread '.', and header M5/LN checked on synthetic and multi-contig fake genomes.",
    ),
    "raw from-fasta": tested(
        "2026-11-30",
        "test_raw_diploid_fasta.py",
        "Diploid .dfna-to-gVCF reconstruction, M5/LN verification, haploid contig support, and full round-trip fidelity checked on synthetic and multi-contig fake genomes.",
    ),
    "raw info": tested(
        "2026-12-07",
        "test_raw_dfasta_info.py",
        "Fast header/index summary and detailed per-contig composition, sex inference, integrity checks, and M5 verification checked on synthetic .dfna and .dfna.gz files.",
    ),
    "raw compare": tested(
        "2026-12-07",
        "test_raw_dfasta_compare.py",
        "Pairwise dFASTA-vs-dFASTA (SNVs, deletions, insertion contigs, regions) and dFASTA-vs-microarray concordance and mismatch reporting checked on synthetic fixtures.",
    ),
    "raw phase": tested(
        "2026-12-07",
        "test_raw_dfasta_phase.py",
        "Mendelian trio and duo phasing of child .dfna into maternal and paternal .hfna.gz across autosomes, deletions, insertion contigs, chrM, chrY, and male chrX.",
    ),
}

NEEDS = {
    "raw to-fasta": _n(
        MINUTES,
        "bcftools",
        "bgzip",
        "samtools",
        "tabix",
        scale=" from a gVCF (hours from a BAM/CRAM)",
    ),
    "raw from-fasta": _n(MINUTES, "bgzip", "samtools", "tabix"),
    "raw info": _n(SECONDS, scale=" (minutes with --detailed on whole genomes)"),
    "raw compare": _n(SECONDS, scale=" (minutes for two whole-genome .dfna files)"),
    "raw phase": _n(MINUTES, "bgzip", "samtools"),
}

cmd_to_fasta = command_handler("wgsextract_cli.commands.raw_consensus", "cmd_to_fasta")
cmd_from_fasta = command_handler(
    "wgsextract_cli.commands.raw_consensus", "cmd_from_fasta"
)
cmd_info = command_handler("wgsextract_cli.commands.raw_info", "cmd_info")
cmd_compare = command_handler("wgsextract_cli.commands.raw_compare", "cmd_compare")
cmd_phase = command_handler("wgsextract_cli.commands.raw_phase", "cmd_phase")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "raw",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw"],
    )
    subs = parser.add_subparsers(dest="raw_cmd", required=True)

    to_fasta = subs.add_parser(
        "to-fasta",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-to-fasta"],
    )
    add_arguments(to_fasta, RawToFastaParams)
    to_fasta.set_defaults(func=cmd_to_fasta)

    from_fasta = subs.add_parser(
        "from-fasta",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-from-fasta"],
    )
    add_arguments(from_fasta, RawFromFastaParams)
    from_fasta.set_defaults(func=cmd_from_fasta)

    info_parser = subs.add_parser(
        "info",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-info"],
    )
    add_arguments(info_parser, RawInfoParams)
    info_parser.set_defaults(func=cmd_info)

    compare_parser = subs.add_parser(
        "compare",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-compare"],
    )
    add_arguments(compare_parser, RawCompareParams)
    compare_parser.set_defaults(func=cmd_compare)

    phase_parser = subs.add_parser(
        "phase",
        parents=[base_parser],
        help=CLI_HELP["cmd_raw-phase"],
    )
    add_arguments(phase_parser, RawPhaseParams)
    phase_parser.set_defaults(func=cmd_phase)
