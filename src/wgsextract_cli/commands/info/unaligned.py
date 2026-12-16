"""Info card lines about the reads and the file's state, and the card of an
unaligned BAM (uBAM), which has no alignment to report on."""

from collections.abc import Mapping
from typing import Any

from wgsextract_cli.core.command_messages.info import LOG_MESSAGES


def read_length_lines(lengths: Mapping[str, Any] | None, detailed: bool) -> list[str]:
    """Long reads' N50, mapped fraction and (detailed) length histogram."""
    if not lengths:
        return []
    lines = [f"{'Read N50':<28}{lengths['read_n50']:,} bp, {lengths['method']}"]
    if lengths.get("mapped_read_pct") is not None:
        lines.append(
            f"{'Mapped Reads':<28}{lengths['mapped_read_pct']:.1f} % of reads, "
            f"{lengths['mapped_read_method']}"
        )
    elif lengths.get("mapped_read_method"):
        lines.append(f"{'Mapped Reads':<28}{lengths['mapped_read_method']}")
    if detailed:
        lines.append(f"{'Read Lengths':<28}{'reads':>8}{'bases':>8}")
        for row in lengths["length_histogram"]:
            low, high = row["min_bp"] / 1000, row["max_bp"]
            label = f"{low:g}-{high / 1000:g} kb" if high else f">= {low:g} kb"
            lines.append(
                f"  {label:<26}{row['reads_pct']:>7.1f}%{row['bases_pct']:>7.1f}%"
            )
    return lines


# The reference model of a header with no sequences: its reads aren't aligned.
UNALIGNED_REFERENCE = "None: reads not aligned"

_SORT_ORDERS = {"coordinate": "Sorted", "queryname": "Name sorted"}


def _sort_label(fstats: Mapping[str, Any]) -> str:
    """Coordinate-sorted (what Sorted means elsewhere), name-sorted (mates
    side by side), or unsorted."""
    if fstats.get("sorted"):
        return "Sorted"
    return _SORT_ORDERS.get(str(fstats.get("sort_order")), "Unsorted")


def file_stats_line(fstats: Mapping[str, Any]) -> str:
    state = ["Unaligned"] if fstats.get("unaligned") else []
    state += [
        _sort_label(fstats),
        "Indexed" if fstats.get("indexed") else "Unindexed",
        f"{fstats.get('size_gb', 0):.1f} GBs",
    ]
    return f"{LOG_MESSAGES['info_file_stats']:<28}{', '.join(state)}"


def render_unaligned(data: Mapping[str, Any], detailed: bool) -> str:
    """An unaligned BAM (uBAM): reads not mapped to any reference, so no
    depth, coverage, sex or reference model; sort and index don't apply."""
    lines = [
        f"{'Alignment':<28}Unaligned BAM (uBAM): reads are not mapped to a "
        "reference; align it before tools that need coordinates",
        f"{LOG_MESSAGES['info_ref_genome']:<28}None",
    ]
    if detailed and data.get("unaligned_reads") is not None:
        reads = int(data["unaligned_reads"])
        lines.append(f"{LOG_MESSAGES['info_read_segs']:<28}{reads / 1_000_000:.1f} M")
        if data.get("avg_read_len"):
            gbases = reads * float(data["avg_read_len"]) / 10**9
            lines.append(f"{LOG_MESSAGES['info_gigabases']:<28}{gbases:.2f}")
    if data.get("avg_read_len", 0) > 0:
        pairing = (
            "Paired-end, mates interleaved" if data.get("is_paired") else "Single-end"
        )
        lines.append(
            f"{LOG_MESSAGES['info_avg_read_len']:<28}{data['avg_read_len']:.0f} bp "
            f"(SD={data.get('std_read_len', 0):.0f} bp), {pairing}"
        )
        lines.extend(read_length_lines(data.get("read_lengths"), detailed))
    else:
        lines.append(
            f"{LOG_MESSAGES['info_avg_read_len']:<28}{LOG_MESSAGES['info_could_not_compute']}"
        )
    origin = data.get("file_origin") or {}
    sequencer = (
        origin.get("machine")
        if origin.get("machine_source") == "header" and origin.get("machine")
        else data.get("sequencer")
    )
    if sequencer and sequencer != "Unknown":
        lines.append(f"{LOG_MESSAGES['info_sequencer']:<28}{sequencer}")
    elif detailed and data.get("first_qname"):
        lines.append(
            f"{LOG_MESSAGES['info_sequencer']:<28}Unknown: {data['first_qname']}"
        )
    if data.get("platforms"):
        lines.append(
            f"{LOG_MESSAGES['info_platforms']:<28}Mixed: {', '.join(data['platforms'])}"
        )
    if origin.get("lab"):
        lab_note = " (from filename)" if origin.get("lab_source") == "filename" else ""
        lines.append(f"{'Lab / Center':<28}{origin['lab']}{lab_note}")
    fstats = data.get("file_stats", {})
    lines.append(file_stats_line(fstats))
    if fstats.get("version"):
        lines.append(f"{'File Format':<28}{fstats['version']}")
    return "\n".join(lines) + "\n"
