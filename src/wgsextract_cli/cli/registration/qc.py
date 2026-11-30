from __future__ import annotations

import argparse
from typing import Any

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.qc import (
    FakeDataParams,
    FastpParams,
    FastqcParams,
    MultiqcMetricsParams,
    MultiqcParams,
    QcAncestryParams,
    QcContaminationParams,
    QcRohParams,
    QcVcfParams,
    RelateParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import REPO, experimental, tested
from wgsextract_cli.commands._command_needs import (
    _SMALL,
    HOURS,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.qc import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "qc fastp": tested(
        _REVIEWED, "test_qc_commands.py", "FASTQ processing checked on fixtures."
    ),
    "qc fastqc": tested(
        _REVIEWED,
        "test_qc_commands.py",
        "FastQC reports checked on fixtures when installed.",
    ),
    "qc multiqc": tested(
        _REVIEWED,
        "test_qc_commands.py",
        "MultiQC reports checked on fixtures when installed.",
    ),
    "qc multiqc-metrics": tested(
        _REVIEWED,
        "test_multiqc_metrics.py",
        "Custom content checked against fixture manifests.",
    ),
    "qc vcf": tested(
        _REVIEWED,
        "test_qc_commands.py",
        "bcftools QC statistics checked on fixture VCFs.",
    ),
    "qc relate": tested(
        _REVIEWED,
        "test_somalier_relate.py",
        "Relatedness inputs and output checked on fixture genotypes.",
    ),
    "qc ancestry": experimental(
        _REVIEWED,
        "Reference-dependent ancestry estimates are not clinical classifications.",
        f"{REPO}/blob/main/tests/test_qc_ancestry.py",
    ),
    "qc contamination": tested(
        _REVIEWED,
        "test_contamination.py",
        "Fixture contamination workflow and report checks.",
    ),
    "qc roh": tested(
        _REVIEWED, "test_qc_roh.py", "ROH calls and abstention checked on fixture VCFs."
    ),
    "qc fake-data": tested(
        _REVIEWED,
        "test_fake_data_generation.py",
        "Generated fixture alignments and variants checked with real tools.",
    ),
}

NEEDS = {
    "qc fastp": _n(MINUTES, "fastp"),
    "qc fastqc": _n(HOURS, "fastqc", optional="bcftools multiqc"),
    "qc multiqc": _n(SECONDS, "multiqc", optional="bcftools fastqc", scale=""),
    "qc multiqc-metrics": _n(SECONDS, scale=""),
    "qc vcf": _n(MINUTES, "bcftools"),
    "qc relate": _n(
        MINUTES, "bcftools", "samtools", "somalier", optional="bgzip tabix"
    ),
    "qc ancestry": _n(MINUTES, "samtools", optional="bcftools curl"),
    "qc contamination": _n(MINUTES, "samtools", "verifybamid2", optional="bcftools"),
    "qc roh": _n(MINUTES, "bcftools", "bgzip", "tabix"),
    "qc fake-data": _n(
        SECONDS,
        "bcftools",
        "bgzip",
        "samtools",
        "tabix",
        optional="sambamba",
        scale=_SMALL,
    ),
}


cmd_ancestry = command_handler("wgsextract_cli.commands.qc.ancestry", "cmd_ancestry")
cmd_contamination = command_handler(
    "wgsextract_cli.commands.qc.contamination", "cmd_contamination"
)
cmd_fake_data = command_handler("wgsextract_cli.commands.qc", "cmd_fake_data")
cmd_fastp = command_handler("wgsextract_cli.commands.qc.commands", "cmd_fastp")
cmd_fastqc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_fastqc")
cmd_multiqc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_multiqc")
cmd_multiqc_metrics = command_handler(
    "wgsextract_cli.commands.qc.commands", "cmd_multiqc_metrics"
)
cmd_relate = command_handler("wgsextract_cli.commands.qc", "cmd_relate")
cmd_roh = command_handler("wgsextract_cli.commands.qc.roh", "cmd_roh")
cmd_vcf_qc = command_handler("wgsextract_cli.commands.qc.commands", "cmd_vcf_qc")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("qc", help=CLI_HELP["cmd_qc"])
    qc_subs = parser.add_subparsers(dest="qc_cmd", required=True)
    commands: tuple[tuple[str, type[Params], Any, str], ...] = (
        ("fastp", FastpParams, cmd_fastp, CLI_HELP["cmd_fastp"]),
        ("fastqc", FastqcParams, cmd_fastqc, CLI_HELP["cmd_fastqc"]),
        (
            "multiqc",
            MultiqcParams,
            cmd_multiqc,
            "Combine existing FastQC reports, bcftools stats and WGS Extract result manifests into one local HTML report.",
        ),
        (
            "multiqc-metrics",
            MultiqcMetricsParams,
            cmd_multiqc_metrics,
            "Write MultiQC custom-content files (wgsextract_*_mqc.json) from result manifests; MultiQC isn't needed.",
        ),
        ("vcf", QcVcfParams, cmd_vcf_qc, CLI_HELP["cmd_vcf-qc"]),
        ("relate", RelateParams, cmd_relate, CLI_HELP["cmd_qc-relate"]),
        ("ancestry", QcAncestryParams, cmd_ancestry, CLI_HELP["cmd_qc-ancestry"]),
        (
            "contamination",
            QcContaminationParams,
            cmd_contamination,
            CLI_HELP["cmd_qc-contamination"],
        ),
        ("roh", QcRohParams, cmd_roh, CLI_HELP["cmd_qc-roh"]),
        ("fake-data", FakeDataParams, cmd_fake_data, CLI_HELP["cmd_fake-data"]),
    )
    for name, cls, func, help_text in commands:
        sub = qc_subs.add_parser(name, parents=[base_parser], help=help_text)
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
        if cls is QcVcfParams:
            sub.set_defaults(_one_vcf_input=True)  # see dispatch
