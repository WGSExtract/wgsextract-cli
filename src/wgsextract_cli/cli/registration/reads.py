from __future__ import annotations

import argparse

from wgsextract_cli.api._cli import add_arguments
from wgsextract_cli.api._specs.extract import ReadsExtractParams
from wgsextract_cli.api._specs.reads import (
    ReadsAlignParams,
    ReadsArchiveParams,
    ReadsBasecallParams,
    ReadsIndexParams,
    ReadsMergeParams,
    ReadsRealignParams,
    ReadsRepairParams,
    ReadsRestoreParams,
    ReadsSortParams,
    ReadsSplitParams,
    ReadsSubsetParams,
    ReadsUnindexParams,
    ReadsUnsortParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._command_needs import (
    _SAM,
    HOURS,
    INSTANT,
    MINUTES,
    _n,
)
from wgsextract_cli.commands._messages.bam import CLI_HELP as BAM_HELP
from wgsextract_cli.commands._messages.reads import CLI_HELP as READS_HELP
from wgsextract_cli.commands._messages.repair import CLI_HELP as REPAIR_HELP
from wgsextract_cli.core.command_messages.align import CLI_HELP as ALIGN_HELP
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.realign import CLI_HELP as REALIGN_HELP

NEEDS = {
    "reads align": _n(
        HOURS,
        *_SAM,
        optional="bcftools bonefish bwa bwa-mem2 bwa-mem3 gatk minimap2 pbmm2 rgatk sambamba samblaster",
    ),
    "reads realign": _n(
        HOURS,
        *_SAM,
        optional=(
            "bcftools bgzip bonefish bwa bwa-mem2 bwa-mem3 gatk minimap2 pbmm2 rgatk sambamba samblaster"
        ),
    ),
    "reads basecall": _n(
        HOURS, "dorado", "samtools", scale=" for a MinION flow cell on a GPU"
    ),
    "reads sort": _n(HOURS, *_SAM, optional="bcftools sambamba"),
    "reads unsort": _n(HOURS, *_SAM, optional="bcftools"),
    "reads index": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
    "reads unindex": _n(INSTANT, *_SAM),
    "reads merge": _n(HOURS, *_SAM, optional="bcftools"),
    "reads split": _n(HOURS, "bgzip"),
    "reads subset": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
    "reads extract": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
    "reads repair": _n(MINUTES, *_SAM, optional="bcftools"),
    "reads archive": _n(MINUTES),
    "reads restore": _n(MINUTES),
}


cmd_align = command_handler(
    "wgsextract_cli.commands.align", "run_align", ReadsAlignParams
)
cmd_realign = command_handler(
    "wgsextract_cli.commands.realign", "run_realign", ReadsRealignParams
)
cmd_basecall = command_handler(
    "wgsextract_cli.commands.basecall", "run_basecall", ReadsBasecallParams
)
cmd_sort = command_handler("wgsextract_cli.commands.bam", "cmd_sort")
cmd_unsort = command_handler("wgsextract_cli.commands.bam", "cmd_unsort")
cmd_index = command_handler("wgsextract_cli.commands.bam", "cmd_index")
cmd_unindex = command_handler("wgsextract_cli.commands.bam", "cmd_unindex")
cmd_merge = command_handler("wgsextract_cli.commands.bam", "cmd_merge")
cmd_split = command_handler("wgsextract_cli.commands.fastq_sets", "cmd_split")
cmd_extract = command_handler("wgsextract_cli.commands.extract", "cmd_reads_extract")
cmd_subset = command_handler("wgsextract_cli.commands.extract", "cmd_bam_subset")
cmd_repair = command_handler("wgsextract_cli.commands.repair", "repair_bam")
cmd_archive = command_handler("wgsextract_cli.commands.fastq", "cmd_archive")
cmd_restore = command_handler("wgsextract_cli.commands.fastq", "cmd_restore")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("reads", help=READS_HELP["cmd_reads"])
    reads_subs = parser.add_subparsers(dest="reads_cmd", required=True)
    for name, cls, func, help_text, description in (
        ("align", ReadsAlignParams, cmd_align, ALIGN_HELP["cmd_align"], None),
        ("realign", ReadsRealignParams, cmd_realign, REALIGN_HELP["cmd_realign"], None),
        (
            "basecall",
            ReadsBasecallParams,
            cmd_basecall,
            READS_HELP["cmd_basecall"],
            READS_HELP["cmd_basecall"],
        ),
        ("sort", ReadsSortParams, cmd_sort, BAM_HELP["cmd_sort"], None),
        ("unsort", ReadsUnsortParams, cmd_unsort, BAM_HELP["cmd_unsort"], None),
        ("index", ReadsIndexParams, cmd_index, BAM_HELP["cmd_index"], None),
        ("unindex", ReadsUnindexParams, cmd_unindex, BAM_HELP["cmd_unindex"], None),
        ("merge", ReadsMergeParams, cmd_merge, BAM_HELP["cmd_bam-merge"], None),
        ("split", ReadsSplitParams, cmd_split, READS_HELP["cmd_split"], None),
        (
            "extract",
            ReadsExtractParams,
            cmd_extract,
            "Extract reads by preset, region, BED or gene.",
            None,
        ),
        ("subset", ReadsSubsetParams, cmd_subset, EXTRACT_HELP["cmd_bam-subset"], None),
        (
            "repair",
            ReadsRepairParams,
            cmd_repair,
            REPAIR_HELP["cmd_repair-ftdna-bam"],
            None,
        ),
        ("archive", ReadsArchiveParams, cmd_archive, READS_HELP["cmd_archive"], None),
        ("restore", ReadsRestoreParams, cmd_restore, READS_HELP["cmd_restore"], None),
    ):
        kwargs: dict[str, object] = {"parents": [base_parser], "help": help_text}
        if description is not None:
            kwargs["description"] = description
        sub = reads_subs.add_parser(name, **kwargs)  # type: ignore[arg-type]
        add_arguments(sub, cls)
        sub.set_defaults(func=func)
