from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_typed_subcommand
from wgsextract_cli.api._specs.consensus import (
    ConsensusCompareParams,
    ConsensusDfastaParams,
    ConsensusHfastaParams,
    ConsensusPhaseParams,
    ConsensusToGvcfParams,
)
from wgsextract_cli.api._specs.extract import ConsensusMtParams
from wgsextract_cli.api.vcf_specs.files import ConsensusApplyParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.core.command_messages.consensus import CLI_HELP as CONSENSUS_HELP
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

cmd_mito_fasta = command_handler("wgsextract_cli.commands.extract", "cmd_mito_fasta")
cmd_apply = command_handler("wgsextract_cli.commands.consensus.apply", "cmd_to_fasta")
cmd_dfasta = command_handler("wgsextract_cli.commands.consensus.dfasta", "cmd_to_fasta")
cmd_hfasta = command_handler("wgsextract_cli.commands.consensus.hfasta", "cmd_hfasta")
cmd_from_fasta = command_handler(
    "wgsextract_cli.commands.consensus.dfasta", "cmd_from_fasta"
)
cmd_compare = command_handler(
    "wgsextract_cli.commands.consensus.compare", "cmd_compare"
)
cmd_phase = command_handler("wgsextract_cli.commands.consensus.phase", "cmd_phase")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "consensus", help="Make, compare or phase consensus sequences."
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
        help_text=CONSENSUS_HELP["cmd_consensus-dfasta"],
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusHfastaParams,
        cmd_hfasta,
        help_text=CONSENSUS_HELP["cmd_consensus-hfasta"],
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusToGvcfParams,
        cmd_from_fasta,
        help_text=CONSENSUS_HELP["cmd_consensus-to-gvcf"],
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusCompareParams,
        cmd_compare,
        help_text=CONSENSUS_HELP["cmd_consensus-compare"],
    )
    add_typed_subcommand(
        subs,
        base_parser,
        ConsensusPhaseParams,
        cmd_phase,
        help_text=CONSENSUS_HELP["cmd_consensus-phase"],
    )
