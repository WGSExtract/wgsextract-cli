from __future__ import annotations

import argparse
from collections.abc import Callable

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.health import (
    HealthAcmgParams,
    HealthCallabilityParams,
    HealthCyp2d6Params,
    HealthHlaParams,
    HealthPanelAuditParams,
    HealthPanelBedParams,
    HealthPanelCheckParams,
    HealthParalogsParams,
    HealthPgsParams,
    HealthPgxParams,
    HealthRepeatsParams,
    HealthSmnParams,
    HealthTargetCnvParams,
)
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import REPO, experimental, tested, validated
from wgsextract_cli.commands._command_needs import (
    INSTANT,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.health import CLI_HELP
from wgsextract_cli.core.config import settings

_REVIEWED = "2026-11-25"
_TESTS = f"{REPO}/blob/main/tests"

CERTIFICATION = {
    "health acmg": experimental(
        _REVIEWED,
        "Research-only interpretation; no clinical classification is certified.",
        f"{REPO}/blob/main/docs/acmg.md",
    ),
    "health pgx": experimental(
        _REVIEWED,
        "Research pharmacogenomics; fixture workflow tests do not qualify medical recommendations.",
        f"{_TESTS}/test_pharmcat.py",
    ),
    "health callability": tested(
        _REVIEWED,
        "test_reference_evidence.py",
        "Reference and no-call evidence checked on fixture gVCFs.",
    ),
    "health cyp2d6": experimental(
        _REVIEWED,
        "Caller integration fixtures do not qualify CYP2D6 results.",
        f"{_TESTS}/test_genotyping.py",
    ),
    "health hla": experimental(
        _REVIEWED,
        "Caller integration fixtures do not qualify HLA results.",
        f"{_TESTS}/test_genotyping.py",
    ),
    "health paralogs": experimental(
        _REVIEWED,
        "Integration fixtures do not qualify Paraphase calls.",
        f"{_TESTS}/test_typing_paraphase.py",
    ),
    "health smn": experimental(
        _REVIEWED,
        "Caller integration fixtures do not qualify SMN results.",
        f"{_TESTS}/test_genotyping.py",
    ),
    "health repeats": validated(
        _REVIEWED,
        "HG002 ONT repeats compared with GIAB and PacBio PureTarget expansions; long or weakly supported alleles remain uncertain.",
        ("Linux",),
        f"{REPO}/blob/main/docs/ont.md#repeat-expansions",
        f"{_TESTS}/test_typing_str_long_reads.py",
    ),
    "health target-cnv": tested(
        _REVIEWED,
        "test_typing_target_cnv.py",
        "Target-depth and callability checks on fixture alignments; not a clinical validation.",
    ),
    "health pgs": experimental(
        _REVIEWED,
        "Research-only polygenic scores; fixture checks are not clinical calibration.",
        f"{_TESTS}/test_pgs.py",
    ),
    "health panel bed": tested(
        _REVIEWED,
        "test_panel.py",
        "Panel coordinates, aliases and clipping checked on fixture references.",
    ),
    "health panel check": tested(
        _REVIEWED,
        "test_panel_spec.py",
        "Panel inputs and interpretation checked against fixtures.",
    ),
    "health panel audit": experimental(
        _REVIEWED,
        "Capability checks are not a validation of diagnostic completeness.",
        f"{_TESTS}/test_panel_expected_counts.py",
    ),
}

NEEDS = {
    "health acmg": _n(
        MINUTES, "bcftools", "bgzip", "tabix", "fastvep", optional="samtools"
    ),
    "health pgx": _n(
        MINUTES, "bcftools", "pharmcat", "samtools", "tabix", optional="bgzip"
    ),
    "health callability": _n(SECONDS, "bcftools"),
    "health cyp2d6": _n(MINUTES, "cyrius", "minimap2", "samtools", optional="bcftools"),
    "health paralogs": _n(MINUTES, "samtools", optional="paraphase minimap2 bcftools"),
    "health smn": _n(MINUTES, "smn_caller.py", "samtools", optional="bcftools"),
    "health target-cnv": _n(SECONDS, "samtools", optional="bcftools"),
    "health hla": _n(
        MINUTES, "run-t1k", "samtools", "t1k-build.pl", optional="bcftools"
    ),
    "health repeats": _n(
        MINUTES,
        "samtools",
        optional="ExpansionHunter LongTR strkit bcftools",
    ),
    "health pgs": _n(MINUTES, "bcftools", optional="plink2"),
    "health panel bed": _n(INSTANT),
    "health panel check": _n(INSTANT),
    "health panel audit": _n(SECONDS, "bcftools"),
}

cmd_acmg = command_handler("wgsextract_cli.commands.health.acmg", "cmd_acmg")
cmd_pgx = command_handler("wgsextract_cli.commands.health.pharmcat", "cmd_pharmcat")
cmd_callability = command_handler(
    "wgsextract_cli.commands.health.callability", "cmd_callability"
)
cmd_cyp2d6 = command_handler("wgsextract_cli.commands.health.cyp2d6", "cmd_cyp2d6")
cmd_hla = command_handler("wgsextract_cli.commands.health.hla", "cmd_hla")
cmd_paralogs = command_handler(
    "wgsextract_cli.commands.health.paraphase", "cmd_paraphase"
)
cmd_smn = command_handler("wgsextract_cli.commands.health.smn", "cmd_smn")
cmd_repeats = command_handler("wgsextract_cli.commands.health.repeats", "cmd_str")
cmd_target_cnv = command_handler(
    "wgsextract_cli.commands.health.target_cnv", "cmd_target_cnv"
)


def _add_vcf_health_command(
    subs: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
    name: str,
    help_text: str,
    cls: type[Params],
    func: Callable[[argparse.Namespace], None],
) -> None:
    parser = subs.add_parser(name, parents=[base_parser], help=help_text)
    add_arguments(parser, cls, config_defaults=True)
    parser.set_defaults(func=func)
    if issubclass(cls, _VcfFileParams):
        parser.set_defaults(_one_vcf_input=True)
    for action in parser._actions:
        if action.dest == "vcf_input":
            action.default = settings.get("default_input_vcf")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "health",
        help=CLI_HELP["cmd_health"],
        description=CLI_HELP["cmd_health"],
    )
    subs = parser.add_subparsers(dest="health_cmd", required=True)

    _add_vcf_health_command(
        subs,
        base_parser,
        "acmg",
        CLI_HELP["cmd_health-acmg"],
        HealthAcmgParams,
        cmd_acmg,
    )
    _add_vcf_health_command(
        subs,
        base_parser,
        "pgx",
        CLI_HELP["cmd_health-pgx"],
        HealthPgxParams,
        cmd_pgx,
    )
    _add_vcf_health_command(
        subs,
        base_parser,
        "callability",
        CLI_HELP["cmd_health-callability"],
        HealthCallabilityParams,
        cmd_callability,
    )

    cyp2d6 = subs.add_parser(
        "cyp2d6", parents=[base_parser], help=CLI_HELP["cmd_health-cyp2d6"]
    )
    add_arguments(cyp2d6, HealthCyp2d6Params)
    cyp2d6.set_defaults(func=cmd_cyp2d6)

    hla = subs.add_parser("hla", parents=[base_parser], help=CLI_HELP["cmd_health-hla"])
    add_arguments(hla, HealthHlaParams)
    hla.set_defaults(func=cmd_hla)

    paralogs = subs.add_parser(
        "paralogs", parents=[base_parser], help=CLI_HELP["cmd_health-paralogs"]
    )
    add_arguments(paralogs, HealthParalogsParams)
    paralogs.set_defaults(func=cmd_paralogs)

    smn = subs.add_parser("smn", parents=[base_parser], help=CLI_HELP["cmd_health-smn"])
    add_arguments(smn, HealthSmnParams)
    smn.set_defaults(func=cmd_smn)

    repeats = subs.add_parser(
        "repeats", parents=[base_parser], help=CLI_HELP["cmd_health-repeats"]
    )
    add_arguments(repeats, HealthRepeatsParams)
    repeats.set_defaults(func=cmd_repeats)

    target_cnv = subs.add_parser(
        "target-cnv", parents=[base_parser], help=CLI_HELP["cmd_health-target-cnv"]
    )
    add_arguments(target_cnv, HealthTargetCnvParams)
    target_cnv.set_defaults(func=cmd_target_cnv)

    pgs = subs.add_parser("pgs", parents=[base_parser], help=CLI_HELP["cmd_health-pgs"])
    add_arguments(pgs, HealthPgsParams)
    pgs.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.health.pgs", "run_pgs", HealthPgsParams
        )
    )

    panel = subs.add_parser(
        "panel",
        parents=[base_parser],
        help=CLI_HELP["cmd_health-panel"],
        description=CLI_HELP["cmd_health-panel"],
    )
    panel_subs = panel.add_subparsers(dest="panel_cmd", required=True)
    panel_bed = panel_subs.add_parser(
        "bed",
        parents=[base_parser],
        help=CLI_HELP["cmd_health-panel-bed"],
        description=CLI_HELP["cmd_health-panel-bed"],
    )
    add_arguments(panel_bed, HealthPanelBedParams)
    panel_bed.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.health.panel",
            "run_panel_bed",
            HealthPanelBedParams,
        )
    )
    panel_check = panel_subs.add_parser(
        "check",
        parents=[base_parser],
        help=CLI_HELP["cmd_health-panel-check"],
        description=CLI_HELP["cmd_health-panel-check"],
    )
    add_arguments(panel_check, HealthPanelCheckParams)
    panel_check.set_defaults(
        func=command_handler(
            "wgsextract_cli.commands.health._panel_check",
            "run_panel_check",
            HealthPanelCheckParams,
        )
    )
    panel_audit = panel_subs.add_parser(
        "audit",
        parents=[base_parser],
        help=CLI_HELP["cmd_health-panel-audit"],
        description=CLI_HELP["cmd_health-panel-audit"],
    )
    add_arguments(panel_audit, HealthPanelAuditParams)
    panel_audit.set_defaults(
        _one_vcf_input=True,
        func=command_handler(
            "wgsextract_cli.commands.health._panel_audit",
            "run_panel_audit",
            HealthPanelAuditParams,
        ),
    )
