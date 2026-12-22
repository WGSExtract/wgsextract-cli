"""How an alignment was made, judged from a small indexed sample.

Whether duplicates were marked (WGS Extract v4 never marked them), how many
base-quality values the sequencer wrote (binned or full resolution), and
whether the mapping was ALT-aware (see alt_mapping). Callers count unmarked
PCR and optical copies as independent evidence, so they warn about that too.
"""

import logging
import math
import subprocess
from collections.abc import Iterable
from typing import Any

from wgsextract_cli.core.alignment.alt_mapping import alt_unaware, alt_unaware_message
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.quality_binning import has_bin_quality_program
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import run_command

# chr1 here has no gaps or ALT copies in GRCh37 or GRCh38, so a short-read 30x
# genome has ~40,000 reads in it and typically 1-25% are duplicates.
SAMPLE_START, SAMPLE_END = 20_000_000, 20_200_000
MIN_SAMPLE_READS = 2000
# Long reads (PacBio, ONT) aren't duplicate-marked as a rule.
LONG_READ_LENGTH = 1000
QUALITY_SAMPLE = 3000
HEALTH_KEYS = (
    "duplicates_marked",
    "duplicate_pct",
    "quality_levels",
    "quality_binned",
    "alt_aware",
    "map_quality",
    "base_quality",
)
# Mapping quality 255 means "not available" (SAM spec).
_MAPQ_UNAVAILABLE = 255


def _map_quality(values: Iterable[int]) -> list[float] | None:
    """Mean and standard deviation of the sampled reads' mapping qualities."""
    known = [v for v in values if v != _MAPQ_UNAVAILABLE]
    if not known:
        return None
    mean = sum(known) / len(known)
    sd = math.sqrt(sum((v - mean) ** 2 for v in known) / len(known))
    return [round(mean, 1), round(sd, 1)]


def _base_quality(quals: Iterable[str]) -> list[float] | None:
    """Percent of the sampled bases at Q30 or better, and at Q20 or better."""
    total = q30 = q20 = 0
    for qual in quals:
        if qual == "*":
            continue
        for char in qual:
            score = ord(char) - 33
            total += 1
            q30 += score >= 30
            q20 += score >= 20
    if not total:
        return None
    return [round(100 * q30 / total, 1), round(100 * q20 / total, 1)]


def _sample_region(header: str) -> str | None:
    for line in header.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = dict(f.split(":", 1) for f in line.split("\t")[1:] if ":" in f)
        if fields.get("SN") in ("chr1", "1") and int(fields.get("LN", 0)) > SAMPLE_END:
            return f"{fields['SN']}:{SAMPLE_START}-{SAMPLE_END}"
    return None


def alignment_health(alignment: PathInput, ref: str | None = None) -> dict[str, Any]:
    """Duplicates, quality levels, ALT awareness, MAPQ (mean, sd) and base quality
    (% >=Q30, >=Q20), None when the sample can't say (no index or chr1, too few
    reads, long reads). quality_binned records our @PG marker without sampling."""
    health: dict[str, Any] = dict.fromkeys(HEALTH_KEYS)
    unaware = alt_unaware(alignment, ref)
    health["alt_aware"] = None if unaware is None else not unaware
    cram = ["-T", ref] if ref else []
    try:
        header = run_command(
            ["samtools", "view", "-H", *cram, str(alignment)], capture_output=True
        ).stdout
        health["quality_binned"] = has_bin_quality_program(header)
        if not alignment_index(alignment):
            return health
        region = _sample_region(header)
        if not region:
            return health
        reads = run_command(
            ["samtools", "view", "-F", "0x900", *cram, str(alignment), region],
            capture_output=True,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug(f"Could not sample {alignment}: {e}")
        return health
    fields = [r.split("\t", 11) for r in reads]
    sample = fields[:QUALITY_SAMPLE]
    if sample:
        health["quality_levels"] = len({c for f in sample for c in f[10]} - {"*"})
        health["base_quality"] = _base_quality(f[10] for f in sample)
    if fields:
        health["map_quality"] = _map_quality(int(f[4]) for f in fields)
    lengths = sorted(len(f[9]) for f in sample)
    if len(fields) < MIN_SAMPLE_READS or lengths[len(lengths) // 2] >= LONG_READ_LENGTH:
        return health
    duplicates = sum(int(f[1]) & 0x400 != 0 for f in fields)
    health["duplicates_marked"] = duplicates > 0
    health["duplicate_pct"] = round(100 * duplicates / len(fields), 1)
    return health


def duplicates_unmarked_message(alignment: PathInput) -> str:
    return (
        f"No read in a sample of {alignment} is marked as a duplicate, so "
        "duplicates were probably never marked (WGS Extract v4 didn't mark "
        "them): PCR and optical copies of a fragment count as independent "
        "evidence, inflating depth and confidence. `wgsextract reads realign` marks them."
    )


def warn_about_alignment(alignment: PathInput, ref: str | None = None) -> None:
    """Warn about an input alignment made in a way that loses or inflates calls:
    ALT-unaware mapping, or duplicates never marked."""
    health = alignment_health(alignment, ref)
    if health["alt_aware"] is False:
        warn("alt_unaware", alt_unaware_message(alignment), path=str(alignment))
    if health["duplicates_marked"] is False:
        warn(
            "duplicates_unmarked",
            duplicates_unmarked_message(alignment),
            path=str(alignment),
        )
