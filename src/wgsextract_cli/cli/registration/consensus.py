from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_typed_subcommand
from wgsextract_cli.api._specs.extract import ConsensusMtParams
from wgsextract_cli.api._specs.raw import ConsensusDfastaParams, ConsensusToGvcfParams
from wgsextract_cli.api.vcf_specs.files import ConsensusApplyParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    _CALL,
    MINUTES,
    _n,
)
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.raw import CLI_HELP as RAW_HELP
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

_REVIEWED = "2026-11-25"

CERTIFICATION = {
    "consensus apply": tested(
        _REVIEWED,
        "test_vcf_consensus.py",
        "Consensus sequence checked on fixture variants and references.",
    ),
    "consensus to-gvcf": tested(
        "2026-11-30",
        "test_raw_diploid_fasta.py",
        "Diploid .dfna-to-gVCF reconstruction, M5/LN verification, haploid contig support, and full round-trip fidelity checked on synthetic and multi-contig fake genomes.",
    ),
    "consensus dfasta": tested(
        "2026-11-30",
        "test_raw_diploid_fasta.py",
        "gVCF-to-.dfna conversion covering IUPAC het SNVs, BDHV het deletions, homozygous deletions, insertion contigs, ref-N vs unread '.', and header M5/LN checked on synthetic and multi-contig fake genomes.",
    ),
    "consensus mt": tested(
        _REVIEWED,
        "test_extract_commands.py",
        "Mitochondrial consensus checked against a planted SNP.",
    ),
}

NEEDS = {
    "consensus apply": _n(MINUTES, "bcftools", "bgzip", "samtools", "tabix"),
    "consensus to-gvcf": _n(MINUTES, "bgzip", "samtools", "tabix"),
    "consensus dfasta": _n(
        MINUTES,
        "bcftools",
        "bgzip",
        "samtools",
        "tabix",
        optional="delly",
        scale=" from a gVCF (hours from a BAM/CRAM)",
    ),
    "consensus mt": _n(MINUTES, *_CALL, optional="sambamba"),
}

cmd_mito_fasta = command_handler("wgsextract_cli.commands.extract", "cmd_mito_fasta")
cmd_apply = command_handler("wgsextract_cli.commands.consensus.apply", "cmd_to_fasta")
cmd_dfasta = command_handler("wgsextract_cli.commands.consensus.dfasta", "cmd_to_fasta")
cmd_from_fasta = command_handler(
    "wgsextract_cli.commands.consensus.dfasta", "cmd_from_fasta"
)


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "consensus", help="Make consensus sequences or reconstruct a gVCF."
    )
    subs = parser.add_subparsers(dest="consensus_cmd", required=True)
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusMtParams,
        cmd_mito_fasta,
        help_text=EXTRACT_HELP["cmd_consensus-mt"],
    )
    add_vcf_command(
        subs,
        base_parser,
        CLI_HELP["cmd_vcf-to-fasta"],
        ConsensusApplyParams,
        cmd_apply,
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusDfastaParams,
        cmd_dfasta,
        help_text=RAW_HELP["cmd_raw-to-fasta"],
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusToGvcfParams,
        cmd_from_fasta,
        help_text=RAW_HELP["cmd_raw-from-fasta"],
    )
