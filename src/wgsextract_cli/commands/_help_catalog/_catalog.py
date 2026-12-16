"""Assembled command help catalog across all command groups."""

from __future__ import annotations

from . import CommandHelp


def _build_catalog() -> dict[str, CommandHelp]:
    from . import (
        ancestry,
        annotate,
        bam,
        call,
        cohort,
        config,
        consensus,
        dev,
        example_genome,
        extract,
        health,
        help,
        info,
        inspect,
        lineage,
        lookup,
        methylation,
        microarray,
        mygenomes,
        qc,
        raw,
        reads,
        ref,
        report,
        report_issue,
        sample,
        serve,
        sign,
        tools,
        vcf,
        vep,
        workflow,
    )

    catalog: dict[str, CommandHelp] = {}
    # Keep the existing command and group order.
    for group in (
        help,
        config,
        inspect,
        info,
        sample,
        mygenomes,
        microarray,
        raw,
        lineage,
        ancestry,
        health,
        extract,
        reads,
        call,
        consensus,
        vcf,
        annotate,
        cohort,
        vep,
        ref,
        tools,
        report,
        lookup,
        report_issue,
        serve,
        example_genome,
        bam,
        qc,
        workflow,
        methylation,
        sign,
        dev,
    ):
        for key, entry in group.ENTRIES.items():
            if key in catalog:
                raise ValueError(
                    f"Duplicate command help key {key!r} in {group.__name__}"
                )
            catalog[key] = entry
    return catalog


COMMAND_HELP = _build_catalog()
