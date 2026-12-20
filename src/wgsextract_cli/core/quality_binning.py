"""Byte tables for lossy Phred+33 binning and bounded size estimates."""

import zlib
from collections.abc import Iterable
from dataclasses import dataclass


def quality_table(scheme: str) -> bytes:
    """256-entry Phred+33 table; bytes outside Q0–93 are unchanged.

    Illumina8 preserves Q0–1 (outside the white paper's called-base bins).
    RTA3 uses our Q3/15/30 boundaries, not instrument calibration tables.
    """
    bins: tuple[tuple[int, int, int], ...]
    if scheme == "illumina8":
        bins = (
            (2, 9, 6),
            (10, 19, 15),
            (20, 24, 22),
            (25, 29, 27),
            (30, 34, 33),
            (35, 39, 37),
            (40, 93, 40),
        )
    elif scheme == "rta3":
        bins = ((0, 2, 2), (3, 14, 12), (15, 29, 23), (30, 93, 37))
    else:
        raise ValueError(f"Unknown quality scheme: {scheme}")
    table = bytearray(range(256))
    for low, high, representative in bins:
        for score in range(low, high + 1):
            table[score + 33] = representative + 33
    return bytes(table)


def bin_qualities(sequence: bytes, quality: bytes, table: bytes) -> bytes:
    """Translate QUAL in one call, restoring qualities at N/n bases."""
    if len(sequence) != len(quality):
        raise ValueError("Sequence and quality lengths differ.")
    translated = quality.translate(table)
    if b"N" not in sequence and b"n" not in sequence:
        return translated
    result = bytearray(translated)
    for index, base in enumerate(sequence):
        if base in (78, 110):
            result[index] = quality[index]
    return bytes(result)


@dataclass(frozen=True)
class QualitySample:
    levels: tuple[int, ...]
    records: int
    saving_percent: float


def sample_quality(
    records: Iterable[tuple[bytes, bytes, bytes, bytes]],
) -> QualitySample:
    """Compare zlib sizes of original/binned records, ≤10k records / 8 MiB.

    Estimate covers serialized records, not a promise about BAM/CRAM codecs.
    Each tuple is (sequence, quality, original record, binned record).
    """
    levels: set[int] = set()
    original, binned = bytearray(), bytearray()
    count = 0
    for _, quality, before, after in records:
        levels.update(value - 33 for value in quality)
        original.extend(before)
        binned.extend(after)
        count += 1
        if count >= 10_000 or len(original) >= 8 << 20:
            break
    before_size = len(zlib.compress(original))
    after_size = len(zlib.compress(binned))
    return QualitySample(
        tuple(sorted(levels)), count, 100 * (1 - after_size / before_size)
    )
