"""Estimate input bytes per region from alignment indexes for chunk planning."""

import gzip
import math
import struct
from collections.abc import Sequence

from wgsextract_cli.core.alignment.splice import BGZF_EOF
from wgsextract_cli.core.utils import WGSExtractError, run_command

# A BAM index's 16 kb windows are read in steps of this many bases.
_SEGMENT_BASES = 1 << 20
Segments = dict[str, list[tuple[int, int]]]


def _crai_rows(index: str) -> list[list[int]]:
    with open(index, "rb") as handle:
        data = handle.read()
    text = gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
    lines = [line.split() for line in text.decode().splitlines()]
    return [[int(field) for field in line[:6]] for line in lines if len(line) >= 6]


def crai_unplaced(index: str) -> tuple[int, int] | None:
    """Where a coordinate-sorted CRAM's records start (its first container)
    and the first container holding unplaced reads, from its index; None
    when it has none. Every container from there to the end holds only
    unplaced reads, but the first may also hold the last contig's."""
    rows = _crai_rows(index)
    unplaced = [row[3] for row in rows if row[0] < 0]
    if not unplaced:
        return None
    return min(row[3] for row in rows), min(unplaced)


def crai_segments(index: str, names: Sequence[str]) -> tuple[Segments, int] | None:
    """Each contig's (position, bytes) slices, and the unmapped reads' bytes,
    from a CRAM index (gzipped or not): one line per slice and reference,
    in the file's order, with the reference ID, start, span, container
    offset, slice offset and slice size. None when the slices are out of
    coordinate order, whatever the header says: reading such a CRAM by
    region misses reads."""
    rows = _crai_rows(index)
    # A slice holding several references has a row for each, each with the
    # whole slice's size.
    shared: dict[tuple[int, int], int] = {}
    for row in rows:
        shared[row[3], row[4]] = shared.get((row[3], row[4]), 0) + 1
    segments: Segments = {}
    unmapped = 0
    last = (-1, 0)
    for reference, start, _, container, slice_, size in rows:
        share = size // shared[container, slice_]
        if reference < 0:
            unmapped += share
            last = (len(names), 0)
            continue
        if (reference, start) < last:
            return None
        last = (reference, start)
        if reference < len(names):
            segments.setdefault(names[reference], []).append((max(1, start), share))
    return segments, unmapped


def bai_segments(index: str, names: Sequence[str], size: int) -> tuple[Segments, int]:
    """Each contig's bytes per _SEGMENT_BASES, and the unplaced reads' bytes,
    from a BAI's linear index (the file offset of each 16 kb window) and its
    per-contig offsets and read counts (pseudo-bin 37450). The offsets are of
    compressed blocks: a contig within one block may count 0 bytes."""
    with open(index, "rb") as handle:
        data = handle.read()
    if data[:4] != b"BAI\x01":
        raise WGSExtractError(f"{index} is not a BAI index.")
    (count,) = struct.unpack_from("<i", data, 4)
    offset = 8
    segments: Segments = {}
    end_of_reads = 0
    step = _SEGMENT_BASES >> 14
    for reference in range(count):
        (bins,) = struct.unpack_from("<i", data, offset)
        offset += 4
        span = None
        for _ in range(bins):
            number, chunks = struct.unpack_from("<Ii", data, offset)
            offset += 8
            if number == 37450:
                begin, end, mapped, unmapped = struct.unpack_from("<QQQQ", data, offset)
                if mapped + unmapped:
                    span = (begin >> 16, end >> 16)
            offset += 16 * chunks
        (windows,) = struct.unpack_from("<i", data, offset)
        offset += 4
        starts = struct.unpack_from(f"<{windows}Q", data, offset)
        offset += 8 * windows
        if span is None or reference >= len(names):
            continue
        begin, end = span
        end_of_reads = max(end_of_reads, end)
        marks = [begin]
        for window in range(step, windows, step):
            marks.append(min(end, max(marks[-1], starts[window] >> 16)))
        marks.append(end)
        segments[names[reference]] = [
            (1 + number * _SEGMENT_BASES, after - before)
            for number, (before, after) in enumerate(
                zip(marks, marks[1:], strict=False)
            )
        ]
    tail = size - len(BGZF_EOF) - end_of_reads
    return segments, max(0, tail)


def idxstats_segments(path: str, file_bytes: int) -> tuple[Segments, int]:
    """Each contig's reads spread evenly over its length, weighted by the
    file's size per record, from a BAM index's counts (samtools idxstats):
    for a CSI, which has no linear index."""
    lines = run_command(
        ["samtools", "idxstats", path], capture_output=True
    ).stdout.splitlines()
    counts = [line.split("\t") for line in lines if line.count("\t") == 3]
    records = sum(int(mapped) + int(unmapped) for _, _, mapped, unmapped in counts)
    per_record = file_bytes / max(1, records)
    segments: Segments = {}
    unplaced = 0
    for name, length, mapped, unmapped in counts:
        size = (int(mapped) + int(unmapped)) * per_record
        if name == "*":
            unplaced = round(size)
        elif size:
            pieces = max(1, math.ceil(int(length) / _SEGMENT_BASES))
            segments[name] = [
                (1 + piece * _SEGMENT_BASES, round(size / pieces))
                for piece in range(pieces)
            ]
    return segments, unplaced
