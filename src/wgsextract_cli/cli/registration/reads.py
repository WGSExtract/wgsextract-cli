from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.reads import (
    ExtractRegionParams,
    ReadsAlignParams,
    ReadsArchiveParams,
    ReadsBasecallParams,
    ReadsConvertParams,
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
from wgsextract_cli.api._specs.reads.bin_quality import ReadsBinQualityParams
from wgsextract_cli.api._specs.reads.extract import ReadsExtractParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.bam import CLI_HELP as BAM_HELP
from wgsextract_cli.commands._messages.reads import CLI_HELP as READS_HELP
from wgsextract_cli.commands._messages.repair import CLI_HELP as REPAIR_HELP
from wgsextract_cli.core.command_messages.align import CLI_HELP as ALIGN_HELP
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.realign import CLI_HELP as REALIGN_HELP

cmd_align = command_handler(
    "wgsextract_cli.commands.reads.align",
    "run_align",
    ReadsAlignParams,
    explicit_read_pair="_explicit_read_pair",
    saved_read_pair="_saved_read_pair",
)
cmd_realign = command_handler(
    "wgsextract_cli.commands.reads.realign", "run_realign", ReadsRealignParams
)
cmd_basecall = command_handler(
    "wgsextract_cli.commands.reads.basecall", "run_basecall", ReadsBasecallParams
)
cmd_convert = command_handler("wgsextract_cli.commands.reads.files", "cmd_convert")
cmd_sort = command_handler("wgsextract_cli.commands.reads.files", "cmd_sort")
cmd_unsort = command_handler("wgsextract_cli.commands.reads.files", "cmd_unsort")
cmd_index = command_handler("wgsextract_cli.commands.reads.files", "cmd_index")
cmd_unindex = command_handler("wgsextract_cli.commands.reads.files", "cmd_unindex")
cmd_merge = command_handler("wgsextract_cli.commands.reads.files", "cmd_merge")
cmd_split = command_handler("wgsextract_cli.commands.reads.fastq_sets", "cmd_split")
cmd_extract = command_handler(
    "wgsextract_cli.commands.reads.extract", "cmd_reads_extract"
)
cmd_region = command_handler("wgsextract_cli.commands.reads.region", "cmd_region")
cmd_subset = command_handler("wgsextract_cli.commands.reads.extract", "cmd_bam_subset")
cmd_repair = command_handler("wgsextract_cli.commands.reads.repair", "repair_bam")
cmd_bin_quality = command_handler(
    "wgsextract_cli.commands.reads.bin_quality", "cmd_bin_quality"
)
cmd_archive = command_handler("wgsextract_cli.commands.reads.fastq", "cmd_archive")
cmd_restore = command_handler("wgsextract_cli.commands.reads.fastq", "cmd_restore")


def _post_parse_bin_quality(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    from wgsextract_cli.core.quality_binning import resolve_bins
    from wgsextract_cli.core.utils import UsageError

    try:
        resolve_bins(args.scheme, args.bins)
    except UsageError as exc:
        parser.error(str(exc))


def _post_parse_align(
    args: argparse.Namespace, _parser: argparse.ArgumentParser
) -> None:
    explicit: set[str] = getattr(args, "_explicit_dests", set())
    args._explicit_read_pair = {"r1", "r2"}.issubset(explicit)
    # As with fastp, numeric-repeat families are never paired by inference.
    # Only an unoverridden --genome selection can supply this saved pair.
    args._saved_read_pair = bool(getattr(args, "genome", None)) and not (
        {"r1", "r2", "input"} & explicit
    )
    if getattr(args, "species", "human") != "human" and "input" not in explicit:
        args.input = None


def _post_parse_merge(
    args: argparse.Namespace, _parser: argparse.ArgumentParser
) -> None:
    explicit: set[str] = getattr(args, "_explicit_dests", set())
    inputs = tuple(getattr(args, "inputs", ()) or ())
    if inputs and "input" not in explicit:
        args.input = None
    if "ref" not in explicit:
        from wgsextract_cli.api._specs.reads.files import is_fastq_merge_request

        if is_fastq_merge_request(
            inputs=inputs,
            input_path=getattr(args, "input", None),
            merge_lanes=bool(getattr(args, "merge_lanes", False)),
            merge_runs=bool(getattr(args, "merge_runs", False)),
            interleave=bool(getattr(args, "interleave", False)),
            has_bam_flags=any(
                getattr(args, attr, None) not in (None, False)
                for attr in ("output", "cram", "attach_rg", "sample")
            ),
        ):
            args.ref = None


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
        (
            "convert",
            ReadsConvertParams,
            cmd_convert,
            READS_HELP["cmd_convert"],
            None,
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
        ("region", ExtractRegionParams, cmd_region, EXTRACT_HELP["cmd_region"], None),
        ("subset", ReadsSubsetParams, cmd_subset, EXTRACT_HELP["cmd_bam-subset"], None),
        (
            "repair",
            ReadsRepairParams,
            cmd_repair,
            REPAIR_HELP["cmd_repair-ftdna-bam"],
            None,
        ),
        (
            "bin-quality",
            ReadsBinQualityParams,
            cmd_bin_quality,
            "Rewrite read qualities into fewer levels (lossy).",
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
        defaults: dict[str, object] = {"func": func}
        if name == "bin-quality":
            defaults["_post_parse"] = _post_parse_bin_quality
        elif name == "align":
            defaults["_post_parse"] = _post_parse_align
        elif name == "merge":
            defaults["_post_parse"] = _post_parse_merge
        sub.set_defaults(**defaults)
