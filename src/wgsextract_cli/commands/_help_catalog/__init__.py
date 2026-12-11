"""Examples and outputs for every runnable command (the help contract).

Each command's ``--help`` ends with these, ``wgsextract help <command> --json``
and the published command reference display them. The help tests check that
every runnable command has an entry and that every example parses.

``outputs`` names the files a command writes, which go to the output
directory (--outdir, the configured outdir or the --genome folder) unless the
text says otherwise. A run that registers outputs also writes one
``.manifest.json`` beside its main output; that isn't repeated here.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandHelp:
    examples: tuple[str, ...]
    outputs: str


def _h(outputs: str, *examples: str) -> CommandHelp:
    return CommandHelp(examples, outputs)


# From the curated example-genome catalog (_examples_catalog.EXAMPLES); a test
# checks the 'example-genome' examples name real IDs and tags.
_STARTER_EXAMPLE = "na12878-lowcov-bam"
_PACBIO_TAG = "pacbio"

_VCF_IN = "--vcf-input sample.vcf.gz"
_ANNOTATED = "{name}_annotated.vcf.gz (+ .tbi)"
_SCORED = _ANNOTATED + "; with --min-score N, also {name}_gt_N.vcf.gz."
_LIBRARY = "Into the reference library (reflib)"


def _build_catalog() -> dict[str, CommandHelp]:
    # Group modules import the helpers and constants defined above.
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
        repair,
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
        repair,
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
