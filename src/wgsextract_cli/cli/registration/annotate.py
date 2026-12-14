from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_typed_subcommand
from wgsextract_cli.api._specs.vep import AnnotateVepParams
from wgsextract_cli.api.vcf_specs.annotations import (
    AnnotateAlphamissenseParams,
    AnnotateCaddParams,
    AnnotateChainParams,
    AnnotateClinvarParams,
    AnnotateGerpParams,
    AnnotateGnomadParams,
    AnnotateGnomadSvParams,
    AnnotateGtexParams,
    AnnotatePharmgkbParams,
    AnnotatePhylopParams,
    AnnotateRegulatoryParams,
    AnnotateRevelParams,
    AnnotateSpliceaiParams,
)
from wgsextract_cli.api.vcf_specs.files import AnnotateCustomParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.commands._messages.vep import CLI_HELP as VEP_HELP
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

cmd_annotate = command_handler("wgsextract_cli.commands.vcf.basic", "cmd_annotate")
cmd_clinvar = command_handler(
    "wgsextract_cli.commands.annotate.clinvar_revel", "cmd_clinvar"
)
cmd_revel = command_handler(
    "wgsextract_cli.commands.annotate.clinvar_revel", "cmd_revel"
)
cmd_gnomad = command_handler(
    "wgsextract_cli.commands.annotate.population", "cmd_gnomad"
)
cmd_sv_freq = command_handler(
    "wgsextract_cli.commands.annotate.sv_frequency", "cmd_sv_freq"
)
cmd_pharmgkb = command_handler(
    "wgsextract_cli.commands.annotate.splicing", "cmd_pharmgkb"
)
cmd_regulatory = command_handler(
    "wgsextract_cli.commands.annotate.regulatory", "cmd_regulatory"
)
cmd_gtex = command_handler("wgsextract_cli.commands.annotate.gtex", "cmd_gtex")
cmd_vep = command_handler(
    "wgsextract_cli.commands.annotate.vep", "run_vep", AnnotateVepParams
)
cmd_phylop = command_handler(
    "wgsextract_cli.commands.annotate.population", "cmd_phylop"
)
cmd_cadd = command_handler(
    "wgsextract_cli.commands.annotate.deleteriousness", "cmd_cadd"
)
cmd_gerp = command_handler(
    "wgsextract_cli.commands.annotate.deleteriousness", "cmd_gerp"
)
cmd_spliceai = command_handler(
    "wgsextract_cli.commands.annotate.splicing", "cmd_spliceai"
)
cmd_alphamissense = command_handler(
    "wgsextract_cli.commands.annotate.splicing", "cmd_alphamissense"
)
cmd_chain_annotate = command_handler(
    "wgsextract_cli.commands.annotate.chain", "cmd_chain_annotate"
)


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("annotate", help="Add evidence to variant calls.")
    subs = parser.add_subparsers(dest="annotate_cmd", required=True)
    add_vcf_command(
        subs,
        base_parser,
        CLI_HELP["cmd_annotate"],
        AnnotateCustomParams,
        cmd_annotate,
    )
    for help_text, cls, func in (
        (
            "Annotate VCF with ClinVar pathogenicity data.",
            AnnotateClinvarParams,
            cmd_clinvar,
        ),
        (
            "Annotate VCF with REVEL pathogenicity scores.",
            AnnotateRevelParams,
            cmd_revel,
        ),
        (
            "Annotate VCF with PhyloP conservation scores.",
            AnnotatePhylopParams,
            cmd_phylop,
        ),
        (
            "Annotate VCF with CADD deleteriousness scores (CADD_RAW, CADD_PHRED).",
            AnnotateCaddParams,
            cmd_cadd,
        ),
        (
            "Annotate VCF with GERP++ conservation scores (GERP).",
            AnnotateGerpParams,
            cmd_gerp,
        ),
        (
            "Annotate VCF with gnomAD population frequencies.",
            AnnotateGnomadParams,
            cmd_gnomad,
        ),
        (
            "Annotate SVs with gnomAD-SV/gnomAD-LR frequencies.",
            AnnotateGnomadSvParams,
            cmd_sv_freq,
        ),
        (
            "Annotate VCF with SpliceAI splicing scores.",
            AnnotateSpliceaiParams,
            cmd_spliceai,
        ),
        (
            "Annotate VCF with AlphaMissense pathogenicity scores.",
            AnnotateAlphamissenseParams,
            cmd_alphamissense,
        ),
        (
            "Annotate VCF with PharmGKB drug metabolism data.",
            AnnotatePharmgkbParams,
            cmd_pharmgkb,
        ),
        (
            "Annotate GRCh38 variants with offline SCREEN cCRE overlap (research only).",
            AnnotateRegulatoryParams,
            cmd_regulatory,
        ),
        (
            "Write exact-ALT GRCh38 GTEx v10 eQTL matches.",
            AnnotateGtexParams,
            cmd_gtex,
        ),
        (
            "Apply annotation tracks to a VCF in order.",
            AnnotateChainParams,
            cmd_chain_annotate,
        ),
    ):
        add_vcf_command(subs, base_parser, help_text, cls, func)
    add_typed_subcommand(
        subs,
        base_parser,
        AnnotateVepParams,
        cmd_vep,
        help_text=VEP_HELP["cmd_vep-run"],
        config_defaults=True,
    )
