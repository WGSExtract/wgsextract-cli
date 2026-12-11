from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_typed_subcommand
from wgsextract_cli.api._specs.extract import CallMtParams, CallYParams
from wgsextract_cli.api.vcf_specs.calling import (
    CallAllParams,
    CallCnvParams,
    CallPhaseParams,
    CallSmallParams,
    CallSvParams,
)
from wgsextract_cli.api.vcf_specs.files import CallImputeParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.commands._certification import REPO, experimental, tested, validated
from wgsextract_cli.commands._command_needs import (
    _CALL,
    HOURS,
    MINUTES,
    _n,
)
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

_REVIEWED = "2026-11-25"
_TESTS = f"{REPO}/blob/main/tests"
_ONT = f"{REPO}/blob/main/docs/ont.md"

CERTIFICATION = {
    "call impute": validated(
        _REVIEWED,
        "HG002 ~1× GLIMPSE2 chr21/22 pilot cross-checked against GIAB; not all depths, ancestries or imputation engines.",
        ("macOS",),
        f"{REPO}/issues/1118#issuecomment-7172655613",
        f"{_TESTS}/test_imputation.py",
    ),
    "call phase": validated(
        _REVIEWED,
        "LongPhase and WhatsHap scored against GIAB phasing on HG002 chr20 ONT and a HiFi slice; no whole-genome claim.",
        ("Linux",),
        f"{_ONT}#phasing",
        f"{_TESTS}/test_phasing.py",
    ),
    "call sv": validated(
        _REVIEWED,
        "HG002 ONT Sniffles calls scored against GIAB SV truth; does not qualify Delly or other read types.",
        ("Linux",),
        f"{_ONT}#validation-on-giab-hg002",
        f"{_TESTS}/test_ont_hg002.py",
    ),
    "call cnv": experimental(
        _REVIEWED,
        "Integration fixtures do not qualify CNV accuracy.",
        f"{_TESTS}/test_structural.py",
    ),
    "call small": tested(
        _REVIEWED,
        "test_vcf_callers.py",
        "Caller dispatch and VCF outputs tested on fixtures.",
    ),
    "call all": tested(
        _REVIEWED,
        "test_vcf_call.py",
        "SNP/indel and gVCF orchestration checked on fixture alignments.",
    ),
    "call y": tested(
        _REVIEWED,
        "test_extract_commands.py",
        "Haploid Y calling checked against a planted SNP.",
    ),
    "call mt": tested(
        _REVIEWED,
        "test_extract_commands.py",
        "Haploid mitochondrial calling checked against a planted SNP.",
    ),
}

NEEDS = {
    "call phase": _n(
        HOURS, "bcftools", "samtools", "tabix", optional="longphase whatshap"
    ),
    "call impute": _n(
        HOURS,
        "bcftools",
        "bgzip",
        "samtools",
        "tabix",
        optional="GLIMPSE2_ligate GLIMPSE2_phase",
    ),  # fmt: skip
    "call sv": _n(HOURS, *_CALL, "bgzip", optional="delly pbsv sambamba sniffles"),
    "call cnv": _n(HOURS, "bcftools", "bgzip", "delly", "samtools", "tabix"),
    "call small": _n(
        HOURS,
        "samtools",
        "tabix",
        optional="bcftools bgzip docker freebayes gatk run_clair3.sh run_deepvariant sambamba wgse-clair3 wgse-deepvariant",
    ),
    "call all": _n(HOURS, *_CALL, optional="bgzip delly pbsv sambamba sniffles"),
    "call y": _n(
        MINUTES, "bcftools", "bgzip", "samtools", "tabix", optional="sambamba"
    ),
    "call mt": _n(MINUTES, *_CALL, optional="sambamba"),
}

cmd_mito_vcf = command_handler("wgsextract_cli.commands.extract", "cmd_mito_vcf")
cmd_ydna_vcf = command_handler("wgsextract_cli.commands.extract", "cmd_ydna_vcf")
cmd_small = command_handler(
    "wgsextract_cli.commands.call.small", "run_small", CallSmallParams
)
cmd_call = command_handler("wgsextract_cli.commands.call.all", "cmd_call")
cmd_cnv = command_handler("wgsextract_cli.commands.call.structural", "cmd_cnv")
cmd_sv = command_handler("wgsextract_cli.commands.call.structural", "cmd_sv")
cmd_phase = command_handler("wgsextract_cli.commands.call.phasing", "cmd_phase")
cmd_impute = command_handler("wgsextract_cli.commands.call.imputation", "cmd_impute")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "call", help="Call variants, phase calls or impute genotypes."
    )
    subs = parser.add_subparsers(dest="call_cmd", required=True)
    for help_text, cls, func in (
        (
            CLI_HELP["cmd_small"],
            CallSmallParams,
            cmd_small,
        ),
        (CLI_HELP["cmd_call"], CallAllParams, cmd_call),
        (CLI_HELP["cmd_cnv"], CallCnvParams, cmd_cnv),
        (CLI_HELP["cmd_sv"], CallSvParams, cmd_sv),
        (EXTRACT_HELP["cmd_call-mt"], CallMtParams, cmd_mito_vcf),
        (EXTRACT_HELP["cmd_call-y"], CallYParams, cmd_ydna_vcf),
    ):
        add_typed_subcommand(subs, base_parser, cls, func, help_text=help_text)
    add_vcf_command(
        subs, base_parser, CLI_HELP["cmd_phase"], CallPhaseParams, cmd_phase
    )
    add_vcf_command(
        subs,
        base_parser,
        CLI_HELP["cmd_impute"],
        CallImputeParams,
        cmd_impute,
    )
