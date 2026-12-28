"""Conservative, build-aware sex evidence from distributed non-PAR windows.

These screening thresholds are not validated diagnostic accuracy estimates.
Targeted assays and atypical dosage should remain Unknown.
"""

import math
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core.par_regions import ALIGNMENT_PAR_BUILDS, PAR_REGIONS
from wgsextract_cli.core.utils import run_command

# Half-open non-PAR intervals, keyed by the exact primary contig lengths.
_NONPAR = {
    (reg.x_length, reg.y_length): (reg.x_nonpar_0based, reg.y_nonpar_0based)
    for reg in (PAR_REGIONS[build] for build in ALIGNMENT_PAR_BUILDS)
}
_YQ12_START = {
    PAR_REGIONS["GRCh37"].y_length: 28819361,
    PAR_REGIONS["GRCh38"].y_length: 26673214,
}

# Low-pass sampling: enough reads to compare dosage well below 1x, still from
# indexed windows only, so a CRAM is never decoded whole.
LOW_PASS_WINDOWS = 100
LOW_PASS_WIDTH = 50_000


def nonpar_bounds(chrom: str, length: int) -> tuple[int, int] | None:
    """The zero-based, half-open interval between this contig's PARs."""
    if chrom in {"X", "Y"}:
        side = int(chrom == "Y")
        for lengths, intervals in _NONPAR.items():
            if lengths[side] == length:
                return intervals[side]
    return None


def nonpar_interval(chrom: str, length: int) -> tuple[int, int] | None:
    """One-based sampling interval, excluding the assembly's Yq12 N block."""
    bounds = nonpar_bounds(chrom, length)
    if bounds is None:
        return None
    start, end = bounds
    return start + 1, _YQ12_START.get(length, end) if chrom == "Y" else end


def same_sex_assembly(x_length: int, y_length: int) -> bool:
    """Whether both lengths agree on one supported set of PAR boundaries."""
    return (x_length, y_length) in _NONPAR


def coverage_windows(
    start: int, end: int, count: int = 5, width: int = 10_000
) -> list[tuple[int, int]]:
    """`count` evenly spread interior windows, avoiding telomeric gaps and
    non-PAR edges."""
    width = min(width, (end - start + 1) // count)
    return [
        (left, left + width - 1)
        for i in range(count)
        for left in [start + (end - start + 1 - width) * (2 * i + 1) // (2 * count)]
    ]


def _sampling_intervals(
    contigs: dict[str, tuple[str, int]],
) -> list[tuple[str, str, tuple[int, int]]]:
    """(chrom, contig name, one-based interval) for chr7, chr19 and non-PAR
    X/Y; nothing for assemblies without known PAR boundaries."""
    if (
        "X" not in contigs
        or "Y" not in contigs
        or not same_sex_assembly(contigs["X"][1], contigs["Y"][1])
    ):
        return []
    intervals: list[tuple[str, str, tuple[int, int]]] = []
    for chrom in ("7", "19", "X", "Y"):
        if chrom not in contigs:
            continue
        name, length = contigs[chrom]
        interval = (
            nonpar_interval(chrom, length) if chrom in {"X", "Y"} else (1, length)
        )
        if interval is not None and interval[1] - interval[0] >= 5:
            intervals.append((chrom, name, interval))
    return intervals


def sampled_depth(
    alignment: str,
    contigs: dict[str, tuple[str, int]],
    *,
    reference: str | None = None,
    output: Callable[[list[str]], str] | None = None,
) -> dict[str, tuple[float, float]]:
    """Mean depth and breadth in distributed windows, excluding low-quality,
    duplicate, secondary and supplementary alignments.

    Only GRCh37/38 and CHM13v2.0 sex chromosomes are supported. Unknown assemblies cannot
    supply trustworthy PAR boundaries and return no evidence.
    """
    evidence: dict[str, tuple[float, float]] = {}
    for chrom, name, interval in _sampling_intervals(contigs):
        depth = breadth = bases = 0.0
        for start, end in coverage_windows(*interval):
            command = [
                "samtools",
                "coverage",
                "-H",
                "-q",
                "20",
                "-Q",
                "20",
                "--ff",
                "UNMAP,SECONDARY,QCFAIL,DUP,SUPPLEMENTARY",
                "-r",
                f"{name}:{start}-{end}",
                *(["--reference", reference] if reference else []),
                alignment,
            ]
            text = (
                output(command)
                if output
                else run_command(command, capture_output=True).stdout
            )
            for line in text.splitlines():
                row = line.split("\t")
                if len(row) < 7:
                    continue
                width = int(row[2]) - int(row[1]) + 1
                bases += width
                breadth += float(row[5]) / 100 * width
                depth += float(row[6]) * width
        if bases:
            evidence[chrom] = (depth / bases, breadth / bases)
    return evidence


class ReadDensity(NamedTuple):
    """Low-pass evidence for one chromosome's sampled windows."""

    reads: float  # trimmed mean reads per window
    occupied: float  # fraction of windows holding any read
    spread: float  # covered bases / those expected of randomly placed reads


def _trimmed_mean(values: list[int]) -> float:
    """Mean without the top and bottom tenth: capture targets, repeats and
    assembly gaps make outlier windows."""
    ordered = sorted(values)
    cut = len(ordered) // 10
    kept = ordered[cut : len(ordered) - cut]
    return sum(kept) / len(kept)


def sampled_read_density(
    alignment: str,
    contigs: dict[str, tuple[str, int]],
    *,
    reference: str | None = None,
    output: Callable[[list[str]], str] | None = None,
) -> dict[str, ReadDensity]:
    """Read density over many distributed 50 kb windows, for depths too low for
    `sampled_depth`'s five 10 kb windows.

    One indexed ``samtools bedcov`` pass reads every window, with
    `sampled_depth`'s read filters (MAPQ below 20, unmapped, secondary,
    supplementary, duplicate and QC-failed reads are excluded) and assemblies.
    `spread` compares each window's covered bases with the Poisson expectation
    for its depth, 1 - e^-depth: near 1 for whole-genome reads, far below it
    when reads pile onto narrow targets, however evenly the targets are spaced.
    """
    intervals = _sampling_intervals(contigs)
    if not intervals:
        return {}
    bed = "".join(
        f"{name}\t{start - 1}\t{end}\t{chrom}\n"
        for chrom, name, interval in intervals
        for start, end in coverage_windows(*interval, LOW_PASS_WINDOWS, LOW_PASS_WIDTH)
    )
    from wgsextract_cli.core.temp_directory import configured_temp_directory

    with tempfile.TemporaryDirectory(
        prefix="wgse_sex_", dir=configured_temp_directory()
    ) as folder:
        bed_path = Path(folder, "windows.bed")
        bed_path.write_text(bed, encoding="utf-8", newline="\n")
        command = [
            "samtools",
            "bedcov",
            "-c",
            # Aligned bases only: deletions and skips would widen breadth
            "-j",
            "-d",
            "1",
            "-Q",
            "20",
            # bedcov already drops UNMAP,SECONDARY,QCFAIL,DUP reads
            "-G",
            "SUPPLEMENTARY",
            *(["--reference", reference] if reference else []),
            str(bed_path),
            alignment,
        ]
        text = (
            output(command)
            if output
            else run_command(command, capture_output=True).stdout
        )
    # Columns after the BED's four: summed depth, bases at depth >= 1, reads.
    windows: dict[str, list[tuple[int, int, int, int]]] = {}
    for line in text.splitlines():
        row = line.split("\t")
        if len(row) >= 7:
            width = int(row[2]) - int(row[1])
            windows.setdefault(row[3], []).append(
                (width, int(row[4]), int(row[5]), int(row[6]))
            )
    evidence: dict[str, ReadDensity] = {}
    for chrom, rows in windows.items():
        reads = [n for *_, n in rows]
        expected = sum(w * (1 - math.exp(-depth / w)) for w, depth, *_ in rows if w)
        covered = sum(bases for _, _, bases, _ in rows)
        evidence[chrom] = ReadDensity(
            _trimmed_mean(reads),
            sum(n > 0 for n in reads) / len(reads),
            covered / expected if expected else 0.0,
        )
    return evidence
