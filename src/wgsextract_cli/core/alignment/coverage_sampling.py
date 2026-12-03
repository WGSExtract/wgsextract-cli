"""Window-based measurements shared by alignment QC and info."""

import logging
import tempfile
from collections.abc import Sequence
from pathlib import Path

from wgsextract_cli.core.alignment.metrics import IdxStat, contig_key, is_primary_contig
from wgsextract_cli.core.utils import run_pipeline

SAMPLE_WINDOW_BP = 1000
SAMPLE_WINDOW_BUDGET = 1000
SAMPLE_MIN_WINDOWS_PER_CONTIG = 10
# Smaller contigs (unplaced, alt, decoy) share one sample of at least this many
# windows when measuring long reads' depth.
POOLED_CONTIG_BP = 1_000_000
POOLED_MIN_WINDOWS = 50


def cram_reference_opts(input_p: str, ref_p: str | None) -> list[str]:
    if input_p.lower().endswith(".cram") and ref_p and Path(ref_p).is_file():
        return ["--reference", ref_p]
    return []


def sample_windows(
    targets: Sequence[tuple[str, int, int]],
    budget: int = SAMPLE_WINDOW_BUDGET,
    window_bp: int = SAMPLE_WINDOW_BP,
) -> list[tuple[str, int, int]]:
    """About `budget` evenly spaced, non-overlapping windows (0-based
    half-open, BED style).

    Windows are allocated in proportion to span length so the genome-wide
    estimate is not dominated by short contigs.
    """
    total_len = sum(end - start + 1 for _name, start, end in targets)
    windows = []
    for name, start, end in targets:
        span = end - start + 1
        width = min(window_bp, span)
        count = max(
            SAMPLE_MIN_WINDOWS_PER_CONTIG,
            round(budget * span / total_len),
        )
        count = min(count, span // width)
        spacing = span / count
        for i in range(count):
            win_start = start - 1 + int(i * spacing + (spacing - width) / 2)
            windows.append((name, win_start, win_start + width))
    return windows


def sampled_bp(
    targets: Sequence[tuple[str, int, int]], windows: Sequence[tuple[str, int, int]]
) -> dict[str, int]:
    sampled = {name: 0 for name, _s, _e in targets}
    for name, start, end in windows:
        sampled[name] += end - start
    return sampled


def window_depths(
    input_p: str,
    ref_p: str | None,
    windows: Sequence[tuple[str, int, int]],
    temp_parent: str | None,
) -> dict[str, tuple[int, int]]:
    """(covered positions, summed depth) per contig inside BED-style windows.

    Depth is samtools depth's: secondary, duplicate, QC-failed and unmapped
    records are skipped, and only aligned bases count (not soft clips)."""
    found: dict[str, tuple[int, int]] = {}
    with tempfile.TemporaryDirectory(dir=temp_parent) as tmp:
        bed_p = str(Path(tmp, "windows.bed"))
        depth_p = str(Path(tmp, "depth.tsv"))
        with open(bed_p, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(f"{n}\t{s}\t{e}\n" for n, s, e in windows)
        # view -M uses the index to fetch only reads overlapping the windows
        # (depth -b alone scans the whole file). depth then reports covered
        # positions inside the windows; -a/-aa would walk every genome position.
        with open(depth_p, "wb") as depth_out:
            run_pipeline(
                [
                    [
                        "samtools",
                        "view",
                        "-u",
                        "-M",
                        "-L",
                        bed_p,
                        *cram_reference_opts(input_p, ref_p),
                        input_p,
                    ],
                    ["samtools", "depth", "-b", bed_p, "-"],
                ],
                stdout=depth_out,
                description="Sampled coverage",
            )
        with open(depth_p, encoding="utf-8") as f:
            for line in f:
                parts = line.split("\t")
                if len(parts) >= 3 and (depth := int(parts[2])) > 0:
                    covered, total = found.get(parts[0], (0, 0))
                    found[parts[0]] = (covered + 1, total + depth)
    return found


def _pooled_windows(
    contigs: Sequence[tuple[str, int]], count: int, window_bp: int = SAMPLE_WINDOW_BP
) -> list[tuple[str, int, int]]:
    """About `count` windows evenly spaced along `contigs` laid end to end, so
    thousands of small contigs share one length-weighted sample."""
    total = sum(length for _name, length in contigs)
    spacing = total / count
    windows: list[tuple[str, int, int]] = []
    offset, i = 0, 0
    for name, length in contigs:
        while (pos := int((i + 0.5) * spacing)) < offset + length:
            width = min(window_bp, length)
            start = min(max(pos - offset - width // 2, 0), length - width)
            if windows and windows[-1][0] == name and windows[-1][2] >= start:
                # Merged, so no base is sampled twice.
                windows[-1] = (name, windows[-1][1], start + width)
            else:
                windows.append((name, start, start + width))
            i += 1
        offset += length
    return windows


def contigs_with_reads(
    idx_stats: Sequence[IdxStat],
) -> tuple[list[tuple[str, int, int]], list[tuple[str, int]]]:
    """Contigs with mapped reads: those sampled on their own (chromosomes and
    contigs of 1 Mb or more), and the smaller ones that share a pooled sample."""
    with_reads = [s for s in idx_stats if s["mapped"] and s["length"] > 0]
    own = [
        (s["name"], 1, s["length"])
        for s in with_reads
        if is_primary_contig(s["name"])
        or contig_key(s["name"]) == "M"
        or s["length"] >= POOLED_CONTIG_BP
    ]
    named = {name for name, _s, _e in own}
    pooled = [(s["name"], s["length"]) for s in with_reads if s["name"] not in named]
    return own, pooled


def contig_windows(
    own: Sequence[tuple[str, int, int]],
    pooled: Sequence[tuple[str, int]],
    window_bp: int,
) -> list[tuple[str, int, int]]:
    windows = sample_windows(own, window_bp=window_bp) if own else []
    pool_bp = sum(length for _name, length in pooled)
    if pooled:
        share = SAMPLE_WINDOW_BUDGET * pool_bp / (pool_bp + sum(e for *_, e in own))
        windows += _pooled_windows(
            pooled, max(POOLED_MIN_WINDOWS, round(share)), window_bp
        )
    return windows


def sampled_mapped_bases(
    input_p: str,
    ref_p: str | None,
    idx_stats: Sequence[IdxStat],
    temp_parent: str | None = None,
) -> dict[str, float]:
    """Aligned bases per contig with reads, estimated from the depth of evenly
    spaced 1 kb windows and scaled to the contig's length. Chromosomes and
    other contigs of 1 Mb or more are sampled on their own; the smaller
    unplaced, alt and decoy contigs share a pooled sample, whose mean depth
    each of them gets.

    Long reads need this: a supplementary or secondary record carries the
    whole read (soft-clipped) but aligns only part of it, so records x read
    length overstates their depth, most on repetitive contigs like chrY."""
    own, pooled = contigs_with_reads(idx_stats)
    if not own and not pooled:
        return {}
    windows = contig_windows(own, pooled, SAMPLE_WINDOW_BP)
    logging.info(f"Estimating mean depth from {len(windows)} sampled windows...")
    sampled = sampled_bp([*own, *((n, 1, length) for n, length in pooled)], windows)
    depths = window_depths(input_p, ref_p, windows, temp_parent)
    found = {
        name: depths.get(name, (0, 0))[1] / sampled[name] * length
        for name, _start, length in own
        if sampled[name]
    }
    pool_sampled = sum(sampled[name] for name, _length in pooled)
    if pool_sampled:
        pool_depth = sum(depths.get(name, (0, 0))[1] for name, _length in pooled)
        mean = pool_depth / pool_sampled
        found.update((name, mean * length) for name, length in pooled)
    return found
