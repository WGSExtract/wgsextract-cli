"""Assembled command help catalog across all command groups."""

from __future__ import annotations

from . import CommandHelp


def _build_catalog() -> dict[str, CommandHelp]:
    from . import (
        analyze,
        ancestry,
        annotate,
        bam,
        benchmark,
        call,
        cohort,
        config,
        consensus,
        deps,
        example_genome,
        extract,
        fastq,
        health,
        help,
        info,
        lineage,
        lookup,
        methylation,
        microarray,
        mygenomes,
        pet_align,
        qc,
        raw,
        reads,
        ref,
        report,
        report_delta,
        report_issue,
        sample,
        serve,
        sign,
        vcf,
        vep,
    )

    catalog: dict[str, CommandHelp] = {}
    # Keep the existing command and group order.
    for group in (
        help,
        config,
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
        deps,
        report,
        lookup,
        report_delta,
        report_issue,
        serve,
        example_genome,
        bam,
        qc,
        fastq,
        analyze,
        methylation,
        pet_align,
        sign,
        benchmark,
    ):
        for key, entry in group.ENTRIES.items():
            if key in catalog:
                raise ValueError(
                    f"Duplicate command help key {key!r} in {group.__name__}"
                )
            catalog[key] = entry
    return catalog


COMMAND_HELP = _build_catalog()
