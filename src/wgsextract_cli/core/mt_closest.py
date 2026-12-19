"""Rank published mitogenomes by distance to a sample on comparable positions.

Each side's normalized events are applied to the bundled rCRS and the two
rebuilt sequences are aligned globally. Outside the event windows both
sequences are identical rCRS, so only windows around events (padded by an
identical flank) are aligned, with a small pure-Python affine-gap aligner.
That keeps one comparison at a few thousand matrix cells instead of a
16.5 kb banded matrix, which matters for thousands of published records.
Positions are reported in rCRS coordinates through each base's origin.

Distance counts one per substitution and one per indel run of any length.
Excluded positions are the Marshall 2020 mask, the 3107 placeholder, the
sample's uncalled positions and its mixed or heteroplasmic sites, on both
sides. An indel run is dropped only when its whole footprint is excluded.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from wgsextract_cli.core.mt_comparison_filters import (
    MT_COMPARISON_EXCLUDED_POSITIONS,
    comparison_positions,
)
from wgsextract_cli.core.mt_heteroplasmy import (
    HOMOPLASMIC_LEVEL,
    MIN_DEPTH,
    SUPPORTED_LEVEL,
    Evidence,
)
from wgsextract_cli.core.mt_variant_normalization import (
    MtPlaceholderVariantError,
    MtVariant,
    normalize_variant,
)
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences

MT_CLOSEST_DEFAULT_TOP = 10
MT_CLOSEST_MIN_CALLABLE_FRACTION = 0.95
# Identical rCRS flank around each event window. It exceeds the longest
# rCRS repeat tract affected by common indels (the 303-315 C runs and the
# 514-523 CA repeat), so alternative placements share one window.
_WINDOW_FLANK = 24
# Integer affine costs: a substitution and a gap opening cost the same unit.
# Each further gap base costs half a substitution, so replacing L bases by a
# deletion and an insertion (at least 100 * L) never beats the at most L
# substitutions it would hide; one long gap still beats two short ones.
_MISMATCH_COST = 100
_GAP_OPEN_COST = 100
_GAP_EXTEND_COST = 50
# A gap over an excluded base is marginally cheaper, so among equally good
# placements an indel lands on excluded positions and is dropped there.
_EXCLUDED_GAP_DISCOUNT = 1
# Starting diagonals beyond the length difference; _align widens the band
# whenever the best path reaches its edge, so the result is exact.
_BAND_SLACK = 32


class MtClosestInsufficientEvidenceError(ValueError):
    """The sample has too few callable unmasked positions to rank."""

    def __init__(self, callable_positions: int, unmasked_positions: int) -> None:
        self.callable_positions = callable_positions
        self.unmasked_positions = unmasked_positions
        self.callable_fraction = callable_positions / unmasked_positions
        # Round down so a shortfall never displays as the 95% threshold.
        percent = math.floor(self.callable_fraction * 10_000) / 100
        super().__init__(
            f"Only {callable_positions:,} of {unmasked_positions:,} unmasked "
            f"mtDNA positions ({percent:.2f}%) are callable; --closest needs "
            f"at least {MT_CLOSEST_MIN_CALLABLE_FRACTION:.0%}, so no published "
            "mitogenomes were compared."
        )


class MtSampleEventConflictError(ValueError):
    """Separate sample calls normalize to the same or overlapping events."""


@dataclass(frozen=True)
class MtMixedSite:
    """A heteroplasmic or mixed sample call, listed but not ranked."""

    position: int
    ref: str
    alt: str
    allele_fraction: float


@dataclass(frozen=True)
class MtSampleHaplotype:
    """Homoplasmic normalized events plus explicit evidence about the sample."""

    variants: tuple[MtVariant, ...]
    callable_positions: frozenset[int]
    mixed_sites: tuple[MtMixedSite, ...] = ()


@dataclass(frozen=True)
class MtPublishedMitogenome:
    """One published record, difference-coded against rCRS."""

    accession: str
    haplogroup: str
    variants: tuple[MtVariant, ...]
    # Positions the record leaves out (``N``); excluded on both sides.
    uncalled_positions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class MtDifference:
    """One counted difference in rCRS coordinates; ``-`` marks a gap."""

    position: int
    kind: Literal["substitution", "insertion", "deletion"]
    sample: str
    published: str


@dataclass(frozen=True)
class MtClosestMatch:
    accession: str
    haplogroup: str
    distance: int
    compared_positions: int
    differences: tuple[MtDifference, ...]


@dataclass(frozen=True)
class MtClosestReport:
    callable_fraction: float
    matches: tuple[MtClosestMatch, ...]
    mixed_sites: tuple[MtMixedSite, ...]


# An rCRS origin: (position, 0) for a reference-derived base, (anchor, k) for
# the k-th base inserted after rCRS position ``anchor``.
_Origin = tuple[int, int]


def _event_span(variant: MtVariant) -> tuple[int, int]:
    return variant.position, variant.position + len(variant.ref) - 1


def _windows(
    events: Iterable[MtVariant], length: int, flank: int
) -> list[tuple[int, int]]:
    """Merged rCRS windows around every event on either side."""
    spans = sorted(
        (max(1, start - flank), min(length, end + flank))
        for start, end in map(_event_span, events)
    )
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _segment(
    reference: str, variants: Sequence[MtVariant], start: int, end: int
) -> tuple[str, list[_Origin]]:
    """Rebuild rCRS positions start..end of one haplotype with base origins."""
    bases: list[str] = []
    origins: list[_Origin] = []
    position = start
    for variant in variants:
        first, last = _event_span(variant)
        if last < start or first > end:
            continue
        if first < start or last > end:
            raise ValueError("mtDNA event crosses a comparison window")
        for p in range(position, first):
            bases.append(reference[p - 1])
            origins.append((p, 0))
        # A right-anchored deletion (``1 GA A``) keeps its last REF base.
        offset = (
            len(variant.ref) - len(variant.alt)
            if len(variant.alt) < len(variant.ref)
            and variant.ref.endswith(variant.alt)
            and variant.ref[0] != variant.alt[0]
            else 0
        )
        for i, base in enumerate(variant.alt):
            bases.append(base)
            if i < len(variant.ref):
                origins.append((first + offset + i, 0))
            else:
                origins.append((last, i - len(variant.ref) + 1))
        position = last + 1
    for p in range(position, end + 1):
        bases.append(reference[p - 1])
        origins.append((p, 0))
    return "".join(bases), origins


_Column = tuple[int | None, int | None]


# Alignments shared by records within one ranking; rank_closest clears it and
# it is bounded so repeated library calls can't grow it without limit.
_ALIGNMENTS: dict[tuple[str, str, str, str], tuple[_Column, ...]] = {}
_ALIGNMENT_CACHE_LIMIT = 50_000


def _align(a: str, b: str, wild_a: str, wild_b: str) -> tuple[_Column, ...]:
    """Global affine-gap (Gotoh) alignment; columns index into a and b.

    ``wild_a``/``wild_b`` mark excluded bases with ``1``. A column with an
    excluded base costs nothing, so excluded differences can't pull a gap.
    A deletion can't directly follow an insertion or the reverse.
    """
    key = (a, b, wild_a, wild_b)
    if (cached := _ALIGNMENTS.get(key)) is not None:
        return cached
    n, m = len(a), len(b)
    difference = abs(n - m)
    # Any gapped alignment of equal lengths opens two gaps, so one or two
    # counted substitutions are already optimal; skip the matrix for them.
    if n == m and (
        sum(
            x != y and wa == wb == "0"
            for x, y, wa, wb in zip(a, b, wild_a, wild_b, strict=True)
        )
        <= 2
    ):
        columns: tuple[_Column, ...] = tuple((i, i) for i in range(n))
    else:
        # Widen the band until the banded optimum is provably the full
        # optimum: its path stays off the band edge and costs no more than
        # the cheapest path that could leave the band (two gap openings and
        # the extensions needed to reach diagonal band + 1 and return), or
        # the band covers everything.
        band = difference + _BAND_SLACK
        while True:
            columns, cost, touched_edge = _align_in_band(a, b, wild_a, wild_b, band)
            leaving_cost = 2 * (_GAP_OPEN_COST - _EXCLUDED_GAP_DISCOUNT) + (
                2 * band - difference
            ) * (_GAP_EXTEND_COST - _EXCLUDED_GAP_DISCOUNT)
            if band >= max(n, m) or (not touched_edge and cost <= leaving_cost):
                break
            band *= 2
    if len(_ALIGNMENTS) >= _ALIGNMENT_CACHE_LIMIT:
        _ALIGNMENTS.clear()
    _ALIGNMENTS[key] = columns
    return columns


def _align_in_band(
    a: str, b: str, wild_a: str, wild_b: str, band: int
) -> tuple[tuple[_Column, ...], int, bool]:
    """Gotoh alignment restricted to ``|i - j| <= band``: columns, cost and
    whether the traceback path touched the band edge.

    Rows store only the band: cell (i, j) is at index ``j - i + band``.
    """
    n, m = len(a), len(b)
    inf = 1 << 60
    width = 2 * band + 1
    # match: ends with a[i-1]/b[j-1]; gap_a: a[i-1] against a gap (a
    # deletion from b); gap_b: b[j-1] against a gap.
    match = [[inf] * width for _ in range(n + 1)]
    gap_a = [[inf] * width for _ in range(n + 1)]
    gap_b = [[inf] * width for _ in range(n + 1)]
    match[0][band] = 0
    for i in range(1, min(n, band) + 1):
        gap_a[i][band - i] = (
            (gap_a[i - 1][band - i + 1] + _GAP_EXTEND_COST) if i > 1 else _GAP_OPEN_COST
        ) - (_EXCLUDED_GAP_DISCOUNT if wild_a[i - 1] == "1" else 0)
    for j in range(1, min(m, band) + 1):
        gap_b[0][band + j] = (
            (gap_b[0][band + j - 1] + _GAP_EXTEND_COST) if j > 1 else _GAP_OPEN_COST
        ) - (_EXCLUDED_GAP_DISCOUNT if wild_b[j - 1] == "1" else 0)
    for i in range(1, n + 1):
        previous_m, previous_a, previous_b = match[i - 1], gap_a[i - 1], gap_b[i - 1]
        row_m, row_a, row_b = match[i], gap_a[i], gap_b[i]
        base_a, free_a = a[i - 1], wild_a[i - 1] == "1"
        for j in range(max(1, i - band), min(m, i + band) + 1):
            k = j - i + band
            cost = (
                0
                if free_a or base_a == b[j - 1] or wild_b[j - 1] == "1"
                else _MISMATCH_COST
            )
            row_m[k] = cost + min(previous_m[k], previous_a[k], previous_b[k])
            if k + 1 < width:
                row_a[k] = min(
                    previous_m[k + 1] + _GAP_OPEN_COST,
                    previous_a[k + 1] + _GAP_EXTEND_COST,
                ) - (_EXCLUDED_GAP_DISCOUNT if free_a else 0)
            if k > 0:
                row_b[k] = min(
                    row_m[k - 1] + _GAP_OPEN_COST, row_b[k - 1] + _GAP_EXTEND_COST
                ) - (_EXCLUDED_GAP_DISCOUNT if wild_b[j - 1] == "1" else 0)
    end = m - n + band
    best = min(match[n][end], gap_a[n][end], gap_b[n][end])
    state = (
        "match"
        if match[n][end] == best
        else "gap_a"
        if gap_a[n][end] == best
        else "gap_b"
    )
    columns: list[_Column] = []
    i, j = n, m
    touched_edge = False
    while i > 0 or j > 0:
        k = j - i + band
        touched_edge = touched_edge or k in (0, width - 1)
        if state == "match":
            here = match[i][k]
            cost = (
                0
                if a[i - 1] == b[j - 1] or "1" in (wild_a[i - 1], wild_b[j - 1])
                else _MISMATCH_COST
            )
            columns.append((i - 1, j - 1))
            i, j = i - 1, j - 1
            here -= cost
            state = (
                "match"
                if match[i][k] == here
                else "gap_a"
                if gap_a[i][k] == here
                else "gap_b"
            )
        elif state == "gap_a":
            here = gap_a[i][k] + (_EXCLUDED_GAP_DISCOUNT if wild_a[i - 1] == "1" else 0)
            columns.append((i - 1, None))
            i -= 1
            state = "gap_a" if gap_a[i][k + 1] + _GAP_EXTEND_COST == here else "match"
        else:
            here = gap_b[i][k] + (_EXCLUDED_GAP_DISCOUNT if wild_b[j - 1] == "1" else 0)
            columns.append((None, j - 1))
            j -= 1
            state = "gap_b" if gap_b[i][k - 1] + _GAP_EXTEND_COST == here else "match"
    columns.reverse()
    return tuple(columns), best, touched_edge


def _equivalent_footprints(
    bases: str, origins: Sequence[_Origin], indices: Sequence[int]
) -> list[tuple[int, frozenset[int]]]:
    """rCRS footprints of every placement giving the same indel sequence.

    A deletion of 9205-9206 left-aligns to 9204-9205 in rCRS, so the mask
    test has to see all equivalent placements, not only the aligned one.
    """
    first, last = indices[0], indices[-1]
    shift = 0
    while first > 0 and bases[first - 1] == bases[last]:
        first, last, shift = first - 1, last - 1, shift - 1
    placements = []
    while True:
        placements.append(
            (shift, frozenset(origins[i][0] for i in range(first, last + 1)))
        )
        if last + 1 >= len(bases) or bases[first] != bases[last + 1]:
            return placements
        first, last, shift = first + 1, last + 1, shift + 1


def _wildcards(origins: Sequence[_Origin], compared: frozenset[int]) -> str:
    return "".join("0" if origin[0] in compared else "1" for origin in origins)


def _differences(
    sample: tuple[str, list[_Origin]],
    published: tuple[str, list[_Origin]],
    compared: frozenset[int],
    columns: Sequence[_Column],
) -> list[MtDifference]:
    sample_bases, sample_origins = sample
    published_bases, published_origins = published
    found: list[MtDifference] = []
    run: list[_Column] = []

    def close_run() -> None:
        if not run:
            return
        if run[0][0] is not None:
            indices = [i for i, _ in run if i is not None]
            bases, origins = sample_bases, sample_origins
            other_origins, anchor = published_origins, last_matched[1]
        else:
            indices = [j for _, j in run if j is not None]
            bases, origins = published_bases, published_origins
            other_origins, anchor = sample_origins, last_matched[0]
        placements = _equivalent_footprints(bases, origins, indices)
        # When some equivalent placement is only bases inserted relative to
        # rCRS, the run is an insertion: its footprint is the anchor on the
        # other side, which moves with the placement.
        inserted = any(
            all(origins[i][1] > 0 for i in range(first, first + len(indices)))
            for first in [indices[0] + shift for shift, _ in placements]
        )
        gap = bases[indices[0] : indices[-1] + 1]
        footprint = [origins[i][0] for i in indices]
        difference = (
            MtDifference(min(footprint), "insertion", gap, "-")
            if bases is sample_bases
            else MtDifference(min(footprint), "deletion", "-", gap)
        )
        # Drop the run only when some equivalent placement is entirely masked.
        if all(
            compared.intersection(
                {other_origins[anchor + shift][0]}
                if inserted and 0 <= anchor + shift < len(other_origins)
                else placement
            )
            for shift, placement in placements
        ):
            found.append(difference)
        run.clear()

    last_matched = [-1, -1]
    for column in columns:
        i, j = column
        if i is not None and j is not None:
            last_matched = [i, j]
        if i is None or j is None:
            if run and (run[0][0] is None) != (i is None):
                close_run()
            run.append(column)
            continue
        close_run()
        if sample_bases[i] == published_bases[j]:
            continue
        position = sample_origins[i][0]
        if position in compared and published_origins[j][0] in compared:
            found.append(
                MtDifference(
                    position, "substitution", sample_bases[i], published_bases[j]
                )
            )
    close_run()
    return found


def _check_events(variants: Sequence[MtVariant]) -> tuple[MtVariant, ...]:
    ordered = tuple(sorted(variants))
    for previous, current in pairwise(ordered):
        if current.position <= _event_span(previous)[1]:
            raise ValueError("Overlapping mtDNA events cannot be applied to rCRS")
    return ordered


def compare_haplotypes(
    sample: Sequence[MtVariant],
    published: Sequence[MtVariant],
    compared: frozenset[int],
) -> tuple[MtDifference, ...]:
    """Counted differences between two rebuilt haplotypes on compared sites."""
    reference = pinned_sequences()[0]
    sample_events = _check_events(sample)
    published_events = _check_events(published)
    flank = _WINDOW_FLANK
    while True:
        found: list[MtDifference] = []
        reached_edge = False
        for start, end in _windows(
            (*sample_events, *published_events), len(reference), flank
        ):
            sample_segment = _segment(reference, sample_events, start, end)
            published_segment = _segment(reference, published_events, start, end)
            if sample_segment[0] == published_segment[0]:
                continue
            columns = _align(
                sample_segment[0],
                published_segment[0],
                _wildcards(sample_segment[1], compared),
                _wildcards(published_segment[1], compared),
            )
            # A gap at a window end may continue past it: widen and redo.
            if (None in columns[0] or None in columns[-1]) and flank < len(reference):
                reached_edge = True
                break
            found.extend(
                _differences(sample_segment, published_segment, compared, columns)
            )
        if not reached_edge:
            return tuple(found)
        flank *= 2


def callable_counts(sample_callable: Iterable[int]) -> tuple[int, int]:
    """Callable and total rCRS positions outside the comparison mask."""
    length = len(pinned_sequences()[0])
    unmasked = frozenset(range(1, length + 1)) - MT_COMPARISON_EXCLUDED_POSITIONS
    return len(unmasked.intersection(sample_callable)), len(unmasked)


def callable_fraction(sample_callable: Iterable[int]) -> float:
    """Callable share of rCRS positions outside the comparison mask."""
    callable_positions, unmasked = callable_counts(sample_callable)
    return callable_positions / unmasked


def require_enough_evidence(sample: MtSampleHaplotype) -> float:
    """The callable fraction, or MtClosestInsufficientEvidenceError below 95%."""
    callable_positions, unmasked = callable_counts(sample.callable_positions)
    if callable_positions / unmasked < MT_CLOSEST_MIN_CALLABLE_FRACTION:
        raise MtClosestInsufficientEvidenceError(callable_positions, unmasked)
    return callable_positions / unmasked


def rank_closest(
    sample: MtSampleHaplotype,
    published: Iterable[MtPublishedMitogenome],
    top: int = MT_CLOSEST_DEFAULT_TOP,
) -> MtClosestReport:
    """Top ``top`` records by distance, keeping every tie at the cutoff."""
    if top < 1:
        raise ValueError("--closest needs a positive number of records")
    _ALIGNMENTS.clear()
    fraction = require_enough_evidence(sample)
    length = len(pinned_sequences()[0])
    mixed = frozenset(
        p
        for site in sample.mixed_sites
        for p in range(site.position, site.position + len(site.ref))
    )
    compared = comparison_positions(
        sample.callable_positions,
        range(1, length + 1),
        excluded=MT_COMPARISON_EXCLUDED_POSITIONS | mixed,
    )
    matches = sorted(
        (
            MtClosestMatch(
                record.accession,
                record.haplogroup,
                len(differences),
                len(record_compared),
                differences,
            )
            for record in published
            for record_compared in [compared - record.uncalled_positions]
            for differences in [
                compare_haplotypes(sample.variants, record.variants, record_compared)
            ]
        ),
        key=lambda match: (match.distance, match.accession),
    )
    if len(matches) > top:
        cutoff = matches[top - 1].distance
        matches = [match for match in matches if match.distance <= cutoff]
    return MtClosestReport(
        fraction,
        tuple(matches),
        tuple(sorted(sample.mixed_sites, key=lambda site: site.position)),
    )


def sample_from_evidence(evidence: Evidence) -> MtSampleHaplotype:
    """The sample's ranking input from mutserve's calls and read table on rCRS.

    A position is callable with at least ``mt_heteroplasmy.MIN_DEPTH`` reads.
    A call at ``HOMOPLASMIC_LEVEL`` or above is an event; from
    ``SUPPORTED_LEVEL`` up to it, a mixed site; below it, not a difference.
    Calls failing mutserve's filter, without a level, or rejected by
    normalization make their positions uncalled rather than reference.
    """
    callable_positions = {
        position
        for position, reads in evidence.reads.items()
        if reads.depth >= MIN_DEPTH
    }
    variants: list[tuple[MtVariant, int]] = []
    mixed: list[MtMixedSite] = []
    for position, calls in sorted(evidence.calls.items()):
        for call in calls:
            footprint = range(position, position + len(call.ref))
            if not call.passed or call.level is None:
                callable_positions.difference_update(footprint)
            elif call.level >= HOMOPLASMIC_LEVEL:
                try:
                    variants.append(
                        (normalize_variant(position, call.ref, call.alt), position)
                    )
                except MtPlaceholderVariantError:
                    continue
                except ValueError:
                    callable_positions.difference_update(footprint)
            elif call.level >= SUPPORTED_LEVEL:
                mixed.append(MtMixedSite(position, call.ref, call.alt, call.level))
    variants.sort()
    for (previous, previous_call), (current, current_call) in pairwise(variants):
        if current.position <= _event_span(previous)[1]:
            raise MtSampleEventConflictError(
                f"mutserve calls at {previous_call} and {current_call} normalize to "
                f"the same or overlapping rCRS events ({previous.position} "
                f"{previous.ref}>{previous.alt}, {current.position} "
                f"{current.ref}>{current.alt}); the sample's haplotype can't be "
                "rebuilt without losing one of them."
            )
    return MtSampleHaplotype(
        tuple(variant for variant, _ in variants),
        frozenset(callable_positions),
        tuple(mixed),
    )
