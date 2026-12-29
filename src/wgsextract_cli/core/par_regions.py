"""Canonical pseudoautosomal region (PAR1/PAR2) coordinates across human builds.

All stored PAR coordinates are 1-based inclusive ``(start, end)`` intervals.
This module is the single source of truth for PAR1/PAR2 coordinates across
ploidy resolution, sex inference, microarray parsing/export, consensus FASTA
inspection, and bcftools ploidy templates.

X-transposed region (XTR) masking is intentionally excluded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from wgsextract_cli.core.builds import canonical_build, detect_build

Interval = tuple[int, int]
ParPair = tuple[Interval, Interval]


@dataclass(frozen=True)
class ParRegions:
    """Published 1-based inclusive PAR1/PAR2 intervals for one human build."""

    build: str
    x_par1: Interval
    x_par2: Interval
    y_par1: Interval
    y_par2: Interval
    x_length: int
    y_length: int
    source: str

    @property
    def x_pars(self) -> ParPair:
        return (self.x_par1, self.x_par2)

    @property
    def y_pars(self) -> ParPair:
        return (self.y_par1, self.y_par2)

    @property
    def x_nonpar_0based(self) -> Interval:
        """Zero-based half-open interval strictly between X PAR1 and X PAR2."""
        return (self.x_par1[1], self.x_par2[0] - 1)

    @property
    def y_nonpar_0based(self) -> Interval:
        """Zero-based half-open interval strictly between Y PAR1 and Y PAR2."""
        return (self.y_par1[1], self.y_par2[0] - 1)


# Canonical 1-based inclusive PAR1 and PAR2 coordinates by human assembly.
PAR_REGIONS: dict[str, ParRegions] = {
    "NCBI36": ParRegions(
        build="NCBI36",
        x_par1=(1, 2_709_520),
        x_par2=(154_584_238, 154_913_754),
        y_par1=(1, 2_709_520),
        y_par2=(57_443_438, 57_772_954),
        x_length=154_913_754,
        y_length=57_772_954,
        source=(
            "UCSC Genome Browser hg18/NCBI36 assembly description "
            "(https://genome.ucsc.edu/cgi-bin/hgGateway?db=hg18; "
            "X PAR2 start 154,584,238 matches Y PAR2 length 329,517 bp)"
        ),
    ),
    "GRCh37": ParRegions(
        build="GRCh37",
        x_par1=(60_001, 2_699_520),
        x_par2=(154_931_044, 155_260_560),
        y_par1=(10_001, 2_649_520),
        y_par2=(59_034_050, 59_363_566),
        x_length=155_270_560,
        y_length=59_373_566,
        source=(
            "Genome Reference Consortium GRCh37 "
            "(https://www.ncbi.nlm.nih.gov/grc/human)"
        ),
    ),
    "GRCh38": ParRegions(
        build="GRCh38",
        x_par1=(10_001, 2_781_479),
        x_par2=(155_701_383, 156_030_895),
        y_par1=(10_001, 2_781_479),
        y_par2=(56_887_903, 57_217_415),
        x_length=156_040_895,
        y_length=57_227_415,
        source=(
            "Genome Reference Consortium GRCh38 "
            "(https://www.ncbi.nlm.nih.gov/grc/human)"
        ),
    ),
    "T2T-CHM13v2.0": ParRegions(
        build="T2T-CHM13v2.0",
        x_par1=(1, 2_394_410),
        x_par2=(153_925_835, 154_259_566),
        y_par1=(1, 2_458_320),
        y_par2=(62_122_810, 62_460_029),
        x_length=154_259_566,
        y_length=62_460_029,
        source="T2T Consortium CHM13v2.0/HS1 (https://github.com/marbl/CHM13)",
    ),
}

# Builds supported for alignment contig-length-keyed PAR lookups.
ALIGNMENT_PAR_BUILDS: tuple[str, ...] = ("GRCh37", "GRCh38", "T2T-CHM13v2.0")

_CANONICAL_TO_PAR_BUILD: dict[str, str] = {
    "hg18": "NCBI36",
    "hg19": "GRCh37",
    "hg38": "GRCh38",
    "t2t": "T2T-CHM13v2.0",
}
_NCBI36_ALIASES = frozenset({"36", "b36", "build36", "hg18", "ncbi36"})

# bcftools' built-in GRCh38 ploidy preset (`bcftools call --ploidy GRCh38?`)
# ends both male haploid chrX intervals 1 base short of the GRC PAR1/PAR2
# boundaries (1..9,999 and 2,781,480..155,701,381 vs GRC 1..10,000 and
# 2,781,480..155,701,382). GRCh37 uses exact GRC boundaries (0-base offset).
_BCFTOOLS_PLOIDY_X_END_OFFSET: dict[str, int] = {
    "GRCh37": 0,
    "GRCh38": 1,
}


def normalize_par_build(build: str | None) -> str | None:
    """Resolve a build string to a canonical ``PAR_REGIONS`` key, or ``None``."""
    if not build:
        return None
    if build in PAR_REGIONS:
        return build
    canon = canonical_build(build)
    if canon is not None:
        return _CANONICAL_TO_PAR_BUILD.get(canon)
    cleaned = build.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if cleaned in _NCBI36_ALIASES:
        return "NCBI36"
    return None


def get_par_regions(build: str | None) -> ParRegions | None:
    """Return canonical ``ParRegions`` for ``build``, or ``None`` if unknown."""
    key = normalize_par_build(build)
    return PAR_REGIONS.get(key) if key is not None else None


def x_par_intervals(build: str | None) -> ParPair | None:
    """Return 1-based inclusive chrX ``(PAR1, PAR2)`` intervals, or ``None``."""
    regions = get_par_regions(build)
    return regions.x_pars if regions is not None else None


def y_par_intervals(build: str | None) -> ParPair | None:
    """Return 1-based inclusive chrY ``(PAR1, PAR2)`` intervals, or ``None``."""
    regions = get_par_regions(build)
    return regions.y_pars if regions is not None else None


def par_regions_for_x_length(
    x_length: int | None,
    *,
    builds: Sequence[str] = ALIGNMENT_PAR_BUILDS,
) -> ParRegions | None:
    """Resolve ``ParRegions`` by exact primary chrX length."""
    if x_length is None:
        return None
    for build in builds:
        regions = PAR_REGIONS[build]
        if regions.x_length == x_length:
            return regions
    return None


def par_regions_for_y_length(
    y_length: int | None,
    *,
    builds: Sequence[str] = ("NCBI36", "GRCh37", "GRCh38", "T2T-CHM13v2.0"),
) -> ParRegions | None:
    """Resolve ``ParRegions`` by exact primary chrY length."""
    if y_length is None:
        return None
    for build in builds:
        regions = PAR_REGIONS[build]
        if regions.y_length == y_length:
            return regions
    return None


def resolve_par_regions(
    *,
    build: str | None = None,
    contig_lengths: Mapping[str, int] | None = None,
    reference_code: str | None = None,
    x_length: int | None = None,
    y_length: int | None = None,
) -> ParRegions | None:
    """Resolve canonical ``ParRegions`` from contig lengths, build, or metadata."""
    if y_length is not None:
        if regions := par_regions_for_y_length(y_length):
            return regions
    if x_length is not None:
        if regions := par_regions_for_x_length(
            x_length, builds=("NCBI36", "GRCh37", "GRCh38", "T2T-CHM13v2.0")
        ):
            return regions
    if build:
        if regions := get_par_regions(build):
            return regions
    if contig_lengths or reference_code:
        detected = detect_build(
            contig_lengths,
            metadata_build=reference_code,
            include_hg18=True,
        )
        if detected:
            return get_par_regions(detected)
    return None


def y_par_mask_intervals_0based(
    y_length: int,
    *,
    build: str | None = None,
    contig_lengths: Mapping[str, int] | None = None,
    reference_code: str | None = None,
) -> list[Interval] | None:
    """Return 0-based half-open chrY PAR1/PAR2 mask intervals clamped to ``y_length``.

    Returns ``None`` when the reference build cannot be determined.
    """
    regions = resolve_par_regions(
        build=build,
        contig_lengths=contig_lengths,
        reference_code=reference_code,
        y_length=y_length,
    )
    if regions is None:
        return None
    intervals: list[Interval] = []
    for lo1, hi1 in regions.y_pars:
        start0 = max(0, lo1 - 1)
        end0 = min(y_length, hi1)
        if start0 < end0:
            intervals.append((start0, end0))
    return intervals


_MIN_HUMAN_CHRY_PAR_LENGTH = 1_000_000


def resolve_chry_par_masks(
    y_length: int,
    *,
    build: str | None = None,
    contig_lengths: Mapping[str, int] | None = None,
    reference_code: str | None = None,
) -> list[Interval]:
    """Return 0-based half-open chrY PAR1/PAR2 mask intervals for a chrY contig.

    For human-scale chrY contigs (>= 1 Mb), raises ``WGSExtractError`` when the
    reference build cannot be determined so Y PAR regions are never emitted
    unmasked. Small synthetic test contigs without a recognized build return
    an empty list.
    """
    from wgsextract_cli.core.utils import WGSExtractError

    par_masks = y_par_mask_intervals_0based(
        y_length,
        build=build,
        contig_lengths=contig_lengths,
        reference_code=reference_code,
    )
    if par_masks is None:
        if y_length >= _MIN_HUMAN_CHRY_PAR_LENGTH:
            raise WGSExtractError(
                f"Cannot mask chrY PAR1/PAR2 for unknown reference build "
                f"(chrY length {y_length:,} bp). Use a recognized human "
                "reference (NCBI36, GRCh37, GRCh38, or T2T-CHM13v2.0)."
            )
        return []
    return par_masks


def non_par_x_intervals_0based(
    x_length: int,
    *,
    build: str | None = None,
    contig_lengths: Mapping[str, int] | None = None,
    reference_code: str | None = None,
) -> list[Interval] | None:
    """Return 0-based half-open non-PAR chrX intervals clamped to ``x_length``.

    Returns ``None`` when the reference build cannot be determined.
    """
    regions = resolve_par_regions(
        build=build,
        contig_lengths=contig_lengths,
        reference_code=reference_code,
        x_length=x_length,
    )
    if regions is None:
        return None
    non_par = non_par_x_intervals(regions.build)
    if non_par is None:
        return None
    intervals: list[Interval] = []
    for lo1, hi1 in non_par:
        start0 = max(0, lo1 - 1)
        end0 = min(x_length, hi1)
        if start0 < end0:
            intervals.append((start0, end0))
    return intervals


def par_regions_for_xy_lengths(
    x_length: int,
    y_length: int,
    *,
    builds: Sequence[str] = ALIGNMENT_PAR_BUILDS,
) -> ParRegions | None:
    """Resolve ``ParRegions`` when both primary chrX and chrY lengths match."""
    for build in builds:
        regions = PAR_REGIONS[build]
        if regions.x_length == x_length and regions.y_length == y_length:
            return regions
    return None


def is_par_x(pos: int, build: str | None) -> bool | None:
    """Whether 1-based ``pos`` lies in chrX PAR1/PAR2 for ``build``.

    Returns ``None`` when ``build`` is unknown/unclassified.
    """
    pars = x_par_intervals(build)
    if pars is None:
        return None
    return any(lo <= pos <= hi for lo, hi in pars)


def is_par_y(pos: int, build: str | None) -> bool | None:
    """Whether 1-based ``pos`` lies in chrY PAR1/PAR2 for ``build``.

    Returns ``None`` when ``build`` is unknown/unclassified.
    """
    pars = y_par_intervals(build)
    if pars is None:
        return None
    return any(lo <= pos <= hi for lo, hi in pars)


def non_par_x_intervals(build: str | None) -> tuple[Interval, ...] | None:
    """Return 1-based inclusive non-PAR intervals covering chrX for ``build``.

    Includes pre-PAR1 (when PAR1 starts after position 1), the central non-PAR
    body between PAR1 and PAR2, and post-PAR2 (when PAR2 ends before ``x_length``).
    Returns ``None`` when ``build`` is unknown.
    """
    regions = get_par_regions(build)
    if regions is None:
        return None
    intervals: list[Interval] = []
    if regions.x_par1[0] > 1:
        intervals.append((1, regions.x_par1[0] - 1))
    intervals.append((regions.x_par1[1] + 1, regions.x_par2[0] - 1))
    if regions.x_par2[1] < regions.x_length:
        intervals.append((regions.x_par2[1] + 1, regions.x_length))
    return tuple(intervals)


def bcftools_ploidy_x_haploid_bounds(build: str) -> tuple[int, int, int]:
    """Derive ``(pre_par1_end, nonpar_start, nonpar_end)`` for bcftools ploidy files.

    Matches ``bcftools call --ploidy {GRCh37,GRCh38}?`` by applying bcftools'
    documented 1-base GRCh38 end-coordinate offset to the canonical GRC X PAR1
    and PAR2 boundaries in ``PAR_REGIONS``.
    """
    canonical = normalize_par_build(build)
    if canonical not in _BCFTOOLS_PLOIDY_X_END_OFFSET:
        raise ValueError(f"Unsupported bcftools ploidy build: {build!r}")
    regions = PAR_REGIONS[canonical]
    offset = _BCFTOOLS_PLOIDY_X_END_OFFSET[canonical]
    return (
        regions.x_par1[0] - 1 - offset,
        regions.x_par1[1] + 1,
        regions.x_par2[0] - 1 - offset,
    )
