"""Byte tables for lossy Phred+33 binning and bounded size estimates."""

import re
import zlib
from collections.abc import Iterable
from dataclasses import dataclass

from wgsextract_cli.core.utils import UsageError

BIN_QUALITY_PG_ID = "wgsextract-bin-quality"

QualityRange = tuple[int, int, int]
PRESET_SPECS = {
    "illumina8": "0-0=0,1-1=1,2-9=6,10-19=15,20-24=22,25-29=27,30-34=33,35-39=37,40-93=40",
    "rta3": "0-2=2,3-14=11,15-29=25,30-93=37",
}


def has_bin_quality_program(header: str) -> bool:
    """Recognise our quality rewrite's @PG ID, including collision suffixes."""
    return any(
        re.fullmatch(rf"ID:{re.escape(BIN_QUALITY_PG_ID)}(?:\.[0-9]+)?", field)
        is not None
        for line in header.splitlines()
        if line.startswith("@PG\t")
        for field in line.split("\t")[1:]
    )


def parse_bins(spec: str) -> tuple[QualityRange, ...]:
    """Validate complete non-overlapping Q0–93 ranges with in-range values."""
    ranges = []
    for item in spec.split(","):
        match = re.fullmatch(r"(\d+)-(\d*)=(\d+)", item.strip())
        if match is None:
            raise UsageError(
                "--bins needs comma-separated LOW-HIGH=VALUE ranges (e.g. 30-=37)."
            )
        low, high, value = (
            int(match[1]),
            int(match[2]) if match[2] else 93,
            int(match[3]),
        )
        if not 0 <= low <= high <= 93:
            raise UsageError("--bins ranges must be within Q0–93, with LOW <= HIGH.")
        if not low <= value <= high:
            raise UsageError(
                f"--bins value {value} must be within its range {low}-{high} (Q0–93)."
            )
        ranges.append((low, high, value))
    ranges.sort()
    next_score = 0
    for low, high, _ in ranges:
        if low != next_score:
            raise UsageError("--bins must cover Q0–93 with no gaps or overlaps.")
        next_score = high + 1
    if next_score != 94:
        raise UsageError("--bins must cover Q0–93 with no gaps or overlaps.")
    return tuple(ranges)


def resolve_bins(
    scheme: str | None, bins: str | None
) -> tuple[str, tuple[QualityRange, ...]]:
    if bins is not None:
        if scheme is not None:
            raise UsageError("--bins and --scheme are mutually exclusive; choose one.")
        return "custom", parse_bins(bins)
    name = scheme or "illumina8"
    if name not in PRESET_SPECS:
        raise UsageError(f"Unknown quality scheme: {name}")
    return name, parse_bins(PRESET_SPECS[name])


def bins_spec(ranges: tuple[QualityRange, ...]) -> str:
    """Canonical resolved mapping for manifests and program records."""
    return ",".join(f"{low}-{high}={value}" for low, high, value in ranges)


def translate_table(ranges: tuple[QualityRange, ...]) -> bytes:
    """256-entry Phred+33 table; bytes outside Q0–93 are unchanged."""
    table = bytearray(range(256))
    for low, high, representative in ranges:
        for score in range(low, high + 1):
            table[score + 33] = representative + 33
    return bytes(table)


def quality_table(scheme: str) -> bytes:
    """Build a preset using the same validated ranges as custom mappings."""
    return translate_table(resolve_bins(scheme, None)[1])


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
    bases: int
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
    count = bases = 0
    for _, quality, before, after in records:
        levels.update(value - 33 for value in quality)
        bases += len(quality)
        original.extend(before)
        binned.extend(after)
        count += 1
        if count >= 10_000 or len(original) >= 8 << 20:
            break
    before_size = len(zlib.compress(original))
    after_size = len(zlib.compress(binned))
    return QualitySample(
        tuple(sorted(levels)), count, bases, 100 * (1 - after_size / before_size)
    )
