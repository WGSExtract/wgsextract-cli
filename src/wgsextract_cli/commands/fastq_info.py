"""FASTQ inspection for ``inspect``: what a sample's FASTQs hold, from the start of each file.

Read counts are exact for small files and estimated from a bounded prefix
otherwise, so a run takes seconds however large the files are."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.core.alignment.fastq_platform import (
    FastqSampleLimit,
    fastq_platform,
    fastq_sequencer,
)
from wgsextract_cli.core.alignment.read_counts import fastq_statistics
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.fastq_reads import (
    FastqFile,
    fastq_records,
    open_fastq,
    read_origin,
    sample_fastqs,
)
from wgsextract_cli.core.file_origin import extract_fastq_origin
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import verify_paths_exist

# A haploid human genome, for the rough depth the reads would give.
_HUMAN_GENOME_BASES = 3_100_000_000


def compression(path: Path) -> str:
    """``bgzf``, ``gzip`` or ``plain``, from the file's first bytes."""
    with open(path, "rb") as stream:
        head = stream.read(18)
    if head[:2] != b"\x1f\x8b":
        return "plain"
    # BGZF: a gzip member with FEXTRA whose first subfield is BC.
    if len(head) >= 14 and head[3] & 0x04 and head[12:14] == b"BC":
        return "bgzf"
    return "gzip"


def interleaved(path: Path) -> bool:
    """Whether the first two reads are mates 1 and 2 of one pair."""
    try:
        with open_fastq(path) as handle:
            records = fastq_records(handle, path)
            first, second = next(records, None), next(records, None)
    except (OSError, EOFError, WGSExtractError):
        return False
    if first is None or second is None:
        return False
    one, two = read_origin(first[0]), read_origin(second[0])
    if (one.mate, two.mate) != (1, 2):
        return False
    return first[0].split()[0].removesuffix("/1") == second[0].split()[0].removesuffix(
        "/2"
    )


def _layout(files: list[FastqFile], interleaved_input: bool) -> str:
    if interleaved_input:
        return "interleaved pairs"
    mates = {f.name_mate or f.mate for f in files}
    name_mates = {f.name_mate for f in files if f.name_mate is not None}
    if {1, 2} <= mates:
        return "paired (R1 and R2 files)"
    if mates == {2}:
        return "read 2 only (its R1 file is missing)"
    if name_mates == {1}:
        return "read 1 only (its R2 file is missing)"
    return "single-end"


def _file_entry(f: FastqFile) -> dict[str, Any]:
    stats = fastq_statistics(f.path)
    size = f.path.stat().st_size
    return {
        "path": str(f.path),
        "filename": f.path.name,
        "size_bytes": size,
        "size": format_bytes(size),
        "compression": compression(f.path),
        "mate": f.name_mate or f.mate,
        "lane": f.lane,
        "run": f.run,
        "reads": stats.reads if stats else None,
        "estimated": not stats.exact if stats else None,
        "mean_read_length": round(stats.read_length, 1)
        if stats and stats.read_length
        else None,
        # Unrounded, for the sample's base total.
        "_bases": stats.reads * stats.read_length
        if stats and stats.read_length
        else None,
    }


def _platform(path: Path) -> dict[str, Any]:
    info = os.stat(path)
    key = (str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    sequencer = fastq_sequencer(*key)
    try:
        sample = fastq_platform(*key)
    except (FastqSampleLimit, ValueError, OSError) as e:
        logging.warning("Could not sample the reads of %s: %s", path.name, e)
        return {"sequencer": sequencer}
    stats = sample.statistics
    return {
        "sequencer": sequencer,
        "platform": sample.platform,
        "platform_evidence": sample.method,
        "sampled_reads": int(stats["sampled_reads"]),
        "median_read_length": stats["median_length"],
        "n50_read_length": stats["n50_length"],
        "mean_base_quality": round(stats["mean_q"], 1),
        "max_base_quality": int(stats["max_q"]),
    }


def _render(data: dict[str, Any]) -> str:
    def count(value: int | None) -> str:
        return f"{value:,}" if value is not None else "unknown"

    lines = [
        f"Sample:            {data['sample']}",
        f"Layout:            {data['layout']}",
        f"Files:             {len(data['files'])} ({data['size']})",
        f"Reads:             {count(data['reads'])}"
        + (" (estimated)" if data["estimated"] else ""),
    ]
    if data.get("bases"):
        bases = data["bases"]
        amount = f"{bases / 1e9:,.1f} Gb" if bases >= 1e8 else f"{bases / 1e6:,.2f} Mb"
        lines.append(
            f"Bases:             {amount}, about {data['human_depth']:.2f}x of a "
            "human genome"
        )
    if data.get("sequencer"):
        lines.append(f"Sequencer:         {data['sequencer']}")
    if data.get("platform"):
        lines.append(f"Platform:          {data['platform']}")
    origin = data.get("file_origin") or {}
    if origin.get("lab"):
        lab_note = " (from filename)" if origin.get("lab_source") == "filename" else ""
        lines.append(f"Lab / Center:      {origin['lab']}{lab_note}")
    if data.get("median_read_length") is not None:
        lines.append(
            f"Read length:       {data['median_read_length']:,.0f} bp median "
            f"({data['sampled_reads']:,} reads sampled)"
        )
    if data.get("mean_base_quality") is not None:
        lines.append(f"Mean base quality: Q{data['mean_base_quality']:.1f}")
    runs = sorted({f["run"] for f in data["files"] if f["run"]})
    if runs:
        lines.append(f"Runs (flowcells):  {', '.join(runs)}")
    lines.append("")
    lines.append(f"{'File':<44} {'Mate':>4} {'Lane':>4} {'Reads':>14} {'Size':>10}")
    for f in data["files"]:
        lines.append(
            f"{f['filename'][:44]:<44} {f['mate'] or '-':>4} {f['lane'] or '-':>4} "
            f"{count(f['reads']):>14} {f['size']:>10}"
        )
    return "\n".join(lines)


def run_fastq_info(params: InspectParams) -> None:
    from wgsextract_cli.core import execution_context, read_scope
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.fastq_reads import sibling_paths
    from wgsextract_cli.core.paths import online_only_message

    source = Path(params.input)
    verify_paths_exist({"--input": source})
    discovered = sibling_paths(source)
    for sibling in discovered:
        if not read_scope.may_follow(sibling):
            raise WGSExtractError(
                f"Refusing to read FASTQ sibling outside allowed folders: {sibling}"
            )
        if execution_context.current().server_job and (
            execution_context.is_unapproved_online_only(sibling)
        ):
            raise OnlineOnlyError(online_only_message(sibling))
    files = sample_fastqs(source, paths=discovered)
    if not files:
        raise WGSExtractError(f"No FASTQ files found for {source}.")
    result = current_result()
    for f in files:
        result.add_input(f.path, "fastq")

    entries = [_file_entry(f) for f in files]
    interleaved_flags = [interleaved(f.path) for f in files]
    interleaved_input = bool(files) and all(interleaved_flags)
    any_interleaved = any(interleaved_flags)
    known = [e for e in entries if e["reads"] is not None]
    reads = sum(e["reads"] for e in known) if len(known) == len(entries) else None
    bases = (
        sum(e["_bases"] for e in known)
        if reads is not None and all(e["_bases"] for e in known)
        else None
    )
    for e in entries:
        del e["_bases"]
    size_bytes = sum(e["size_bytes"] for e in entries)
    platform_info = _platform(source)
    layout = _layout(files, interleaved_input)
    mixed_interleaved = any_interleaved and not interleaved_input
    # Derive paired status from verified layout: mixed-interleaved multi-file sets
    # stay unknown (None) rather than falsely claiming paired or single-end.
    paired: bool | None = (
        None
        if mixed_interleaved
        else True
        if layout in ("interleaved pairs", "paired (R1 and R2 files)")
        else False
        if layout == "single-end"
        else None
    )
    runs = sorted({e["run"] for e in entries if e["run"]})
    mean_lengths = [
        e["mean_read_length"] for e in entries if e.get("mean_read_length") is not None
    ]
    read_length = platform_info.get("median_read_length") or (
        sum(mean_lengths) / len(mean_lengths) if mean_lengths else None
    )
    data: dict[str, Any] = {
        "sample": files[0].family,
        "layout": layout,
        "interleaved": interleaved_input,
        "files": entries,
        "size_bytes": size_bytes,
        "size": format_bytes(size_bytes),
        "reads": reads,
        # As the sampler counted each file: to its end, or extrapolated.
        "estimated": any(e["estimated"] is not False for e in entries),
        "bases": round(bases) if bases else None,
        "human_depth": round(bases / _HUMAN_GENOME_BASES, 2) if bases else None,
        **platform_info,
        "file_origin": extract_fastq_origin(
            source,
            sequencer=platform_info.get("sequencer"),
            platform=platform_info.get("platform"),
            platform_evidence=platform_info.get("platform_evidence"),
            read_length=read_length,
            paired=paired,
            runs=runs,
        ),
    }
    result.set_details(data)
    result.add_metrics(
        files=len(entries),
        reads=reads,
        bases=data["bases"],
        layout=data["layout"],
        platform=data.get("platform"),
        median_read_length=data.get("median_read_length"),
        mean_base_quality=data.get("mean_base_quality"),
        size_bytes=size_bytes,
    )
    human_output(_render(data))
