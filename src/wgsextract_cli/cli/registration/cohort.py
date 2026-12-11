from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.cohort import (
    CohortExportBeaconParams,
    CohortExportBurdenParams,
    CohortSummarizeParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    MINUTES,
    _n,
)

CERTIFICATION = {
    "cohort export-burden": tested(
        "2026-12-01",
        "test_cohort_burden.py",
        "Private burden genotype, set and covariate files checked on fixture VCFs.",
    ),
    "cohort export-beacon": tested(
        "2026-12-01",
        "test_cohort.py",
        "Aggregate disclosure and Beacon v2 schemas checked on fixture VCFs.",
    ),
    "cohort summarize": tested(
        "2026-11-25",
        "test_cohort.py",
        "Disclosure thresholds and summaries checked on fixture VCFs.",
    ),
}

NEEDS = {
    "cohort export-beacon": _n(MINUTES, "bcftools"),
    "cohort export-burden": _n(MINUTES, "bcftools"),
    "cohort summarize": _n(MINUTES, "bcftools"),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "cohort", help="Summarize or export a local variant cohort."
    )
    subs = parser.add_subparsers(dest="cohort_cmd", required=True)
    summary = subs.add_parser(
        "summarize", parents=[base_parser], help=CohortSummarizeParams.__doc__
    )
    add_arguments(summary, CohortSummarizeParams)
    summary.set_defaults(
        _private_provenance=CohortSummarizeParams.PRIVATE_PROVENANCE,
        func=command_handler(
            "wgsextract_cli.commands.cohort", "run_summary", CohortSummarizeParams
        ),
    )
    beacon = subs.add_parser(
        "export-beacon", parents=[base_parser], help=CohortExportBeaconParams.__doc__
    )
    add_arguments(beacon, CohortExportBeaconParams)
    beacon.set_defaults(
        _private_provenance=CohortExportBeaconParams.PRIVATE_PROVENANCE,
        func=command_handler(
            "wgsextract_cli.commands.cohort_beacon",
            "run_export_beacon",
            CohortExportBeaconParams,
        ),
    )
    burden = subs.add_parser(
        "export-burden", parents=[base_parser], help=CohortExportBurdenParams.__doc__
    )
    add_arguments(burden, CohortExportBurdenParams)
    burden.set_defaults(
        _private_provenance=CohortExportBurdenParams.PRIVATE_PROVENANCE,
        func=command_handler(
            "wgsextract_cli.commands.cohort_burden",
            "run_export_burden",
            CohortExportBurdenParams,
        ),
    )
