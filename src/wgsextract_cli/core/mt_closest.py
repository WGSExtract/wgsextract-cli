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

import bisect
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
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
_Column = tuple[int | None, int | None]
# (state, score, diagonal, furthest j there) a wavefront cell came from.
_Source = tuple[str, int, int, int]
_Fronts = dict[str, dict[int, dict[int, tuple[int, _Source]]]]


def _event_span(variant: MtVariant) -> tuple[int, int]:
    return variant.position, variant.position + len(variant.ref) - 1


def _rebuild(reference: str, variants: Sequence[MtVariant]) -> str:
    """The haplotype: rCRS with each (non-overlapping) event applied."""
    pieces: list[str] = []
    position = 1
    for variant in variants:
        first, last = _event_span(variant)
        pieces.append(reference[position - 1 : first - 1])
        pieces.append(variant.alt)
        position = last + 1
    pieces.append(reference[position - 1 :])
    return "".join(pieces)


def _origin(variants: Sequence[MtVariant], index: int) -> int:
    """rCRS position of haplotype base ``index`` (0-based); an inserted base
    maps to the reference position before it."""
    position, start = 1, 0
    for variant in variants:
        first, last = _event_span(variant)
        if index < start + first - position:
            return position + index - start
        start += first - position
        offset = index - start
        if offset < len(variant.alt):
            # A right-anchored deletion (``1 GA A``) keeps its last REF base.
            if (
                len(variant.alt) < len(variant.ref)
                and variant.ref.endswith(variant.alt)
                and variant.ref[0] != variant.alt[0]
            ):
                return first + len(variant.ref) - len(variant.alt) + offset
            return first + min(offset, len(variant.ref) - 1)
        start += len(variant.alt)
        position = last + 1
    return position + index - start


# WFA costs, the approved ratios scaled to integers: a substitution 2, a gap
# of L bases 1 + L (so one base 2, each further base 1, half a substitution).
_WFA_MISMATCH = 2
_WFA_GAP_OPEN = 1
_WFA_GAP_EXTEND = 1


def _match_run(a: str, b: str, i: int, j: int) -> int:
    """Length of the common run of a[i:] and b[j:], by slice comparison."""
    run, step = 0, 256
    while step:
        if a[i + run : i + run + step] == b[j + run : j + run + step] and (
            i + run + step <= len(a) and j + run + step <= len(b)
        ):
            run += step
        else:
            step //= 2
    while i + run < len(a) and j + run < len(b) and a[i + run] == b[j + run]:
        run += 1
    return run


def wfa_align(a: str, b: str) -> tuple[int, tuple[_Column, ...]]:
    """Exact gap-affine global alignment by wavefronts (Marco-Sola et al.
    2021): cost and columns (index into a or None, index into b or None).

    A gap must be followed by an aligned column before a gap of the other
    kind can open. Diagonal k = j - i; each wavefront stores the furthest j.
    """
    n, m = len(a), len(b)
    target = m - n
    # state -> score -> k -> (j, source); source = (state, score, k, j_before)
    fronts: _Fronts = {
        "M": {},
        "I": {},
        "D": {},
    }

    def get(state: str, score: int, k: int) -> tuple[int, _Source] | None:
        return fronts[state].get(score, {}).get(k)

    def valid(k: int, j: int) -> bool:
        return 0 <= j <= m and 0 <= j - k <= n

    j0 = _match_run(a, b, 0, 0)
    fronts["M"][0] = {0: (j0, ("start", 0, 0, 0))}
    score = 0
    while True:
        for state in ("M", "I", "D"):
            hit = get(state, score, target)
            if hit is not None and hit[0] == m:
                return score, _traceback(fronts, state, score, target)
        score += 1
        # I consumes b (gap in a): k + 1; D consumes a (gap in b): k - 1.
        for state, step in (("I", 1), ("D", -1)):
            layer: dict[int, tuple[int, _Source]] = {}
            for source_state, cost in (
                ("M", _WFA_GAP_OPEN + _WFA_GAP_EXTEND),
                (state, _WFA_GAP_EXTEND),
            ):
                for k, (j, _) in fronts[source_state].get(score - cost, {}).items():
                    new_k, new_j = k + step, j + (1 if step == 1 else 0)
                    if valid(new_k, new_j) and (
                        new_k not in layer or new_j > layer[new_k][0]
                    ):
                        layer[new_k] = (new_j, (source_state, score - cost, k, j))
            if layer:
                fronts[state][score] = layer
        layer = {}
        candidates: list[tuple[int, int, _Source]] = []
        for source_state in ("M", "I", "D"):
            for k, (j, _) in (
                fronts[source_state].get(score - _WFA_MISMATCH, {}).items()
            ):
                candidates.append(
                    (k, j + 1, (source_state, score - _WFA_MISMATCH, k, j))
                )
        # Closing a gap needs a matching aligned column at no extra cost.
        for source_state in ("I", "D"):
            for k, (j, _) in fronts[source_state].get(score, {}).items():
                i = j - k
                if i < n and j < m and a[i] == b[j]:
                    candidates.append((k, j + 1, (source_state, score, k, j)))
        for k, j, source in candidates:
            if valid(k, j) and j - k >= 1 and j >= 1:
                j_end = j + _match_run(a, b, j - k, j)
                if k not in layer or j_end > layer[k][0]:
                    layer[k] = (j_end, source)
        if layer:
            fronts["M"][score] = layer


def _traceback(fronts: _Fronts, state: str, score: int, k: int) -> tuple[_Column, ...]:
    columns: list[_Column] = []
    while True:
        j_end, (source_state, source_score, source_k, source_j) = fronts[state][score][
            k
        ]
        if state == "M":
            start = source_j if source_state == "start" else source_j + 1
            for column_j in range(j_end - 1, start - 1, -1):
                columns.append((column_j - k, column_j))
            if source_state == "start":
                break
            columns.append((source_j - k, source_j))
        elif state == "I":
            columns.append((None, j_end - 1))
        else:
            columns.append((j_end - k - 1, None))
        state, score, k = source_state, source_score, source_k
    columns.reverse()
    return tuple(columns)


def _differences(
    sample: str,
    published: str,
    sample_events: Sequence[MtVariant],
    published_events: Sequence[MtVariant],
    columns: Sequence[_Column],
) -> list[MtDifference]:
    """One difference per substitution column and per gap run."""
    found: list[MtDifference] = []
    index = 0
    while index < len(columns):
        i, j = columns[index]
        if i is not None and j is not None:
            if sample[i] != published[j]:
                found.append(
                    MtDifference(
                        _origin(sample_events, i),
                        "substitution",
                        sample[i],
                        published[j],
                    )
                )
            index += 1
            continue
        end = index
        while (
            end < len(columns)
            and (columns[end][1] is None) == (j is None)
            and (None in columns[end])
        ):
            end += 1
        run = columns[index:end]
        # rCRS bases keep their position; bases inserted relative to rCRS
        # report their anchor, the reference column before them.
        if j is None:
            sample_indices = [c[0] for c in run if c[0] is not None]
            bases = "".join(sample[x] for x in sample_indices)
            position = _origin(sample_events, sample_indices[0])
            found.append(MtDifference(position, "insertion", bases, "-"))
        else:
            published_indices = [c[1] for c in run if c[1] is not None]
            bases = "".join(published[x] for x in published_indices)
            position = _origin(published_events, published_indices[0])
            found.append(MtDifference(position, "deletion", "-", bases))
        index = end
    return found


def _event_footprint(reference: str, variant: MtVariant) -> frozenset[int]:
    """rCRS positions an event touches under every equivalent placement.

    Substitutions: the changed positions. Deletions: the deleted positions
    of every placement sliding through a repeat. Insertions: every anchor,
    the reference position just before the inserted bases. Anything else
    (complex replacements, right-anchored deletions): its REF positions.
    """
    position, ref, alt = variant
    if len(ref) == len(alt):
        return frozenset(position + i for i in range(len(ref)) if ref[i] != alt[i])
    if len(alt) == 1 and ref[0] == alt[0]:
        length = len(ref) - 1
        first = position + 1
        start = first
        while start > 1 and reference[start - 2] == reference[start + length - 2]:
            start -= 1
        end = first
        while (
            end + length - 1 < len(reference)
            and reference[end + length - 1] == reference[end - 1]
        ):
            end += 1
        return frozenset(range(start, end + length))
    if len(ref) == 1 and alt[0] == ref:
        inserted = alt[1:]
        anchors = {position}
        anchor, bases = position, inserted
        while anchor < len(reference) and reference[anchor] == bases[0]:
            anchor, bases = anchor + 1, bases[1:] + bases[0]
            anchors.add(anchor)
        anchor, bases = position, inserted
        while anchor > 1 and reference[anchor - 1] == bases[-1]:
            anchor, bases = anchor - 1, bases[-1] + bases[:-1]
            anchors.add(anchor)
        return frozenset(anchors)
    return frozenset(range(position, position + len(ref)))


def _comparable_events(
    reference: str, variants: Sequence[MtVariant], compared: frozenset[int]
) -> tuple[MtVariant, ...]:
    """Events whose whole footprint, under any placement, is compared.

    Dropping the rest from both haplotypes before alignment means excluded
    evidence can't change a distance."""
    return tuple(
        variant
        for variant in variants
        if _event_footprint(reference, variant) <= compared
    )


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
    """Counted differences between two rebuilt haplotypes on compared sites.

    Events touching an excluded position under any placement are dropped
    from both sides first; the rest are rebuilt into full sequences and
    aligned exactly with WFA.
    """
    reference = pinned_sequences()[0]
    sample_events = _comparable_events(reference, _check_events(sample), compared)
    published_events = _comparable_events(reference, _check_events(published), compared)
    return _compare_filtered(reference, sample_events, published_events)


def _compare_filtered(
    reference: str,
    sample_events: Sequence[MtVariant],
    published_events: Sequence[MtVariant],
) -> tuple[MtDifference, ...]:
    """Differences between two haplotypes whose events are already filtered."""
    if tuple(sample_events) == tuple(published_events):
        return ()
    sample_sequence = _rebuild(reference, sample_events)
    published_sequence = _rebuild(reference, published_events)
    _, columns = wfa_align(sample_sequence, published_sequence)
    return tuple(
        _differences(
            sample_sequence,
            published_sequence,
            sample_events,
            published_events,
            columns,
        )
    )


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


# Shifts up to this are checked for repeats; a record whose event-by-event
# cost exceeds it gets no lower bound and is always aligned.
_REPEAT_SHIFT_LIMIT = 1024


@cache
def repeat_span() -> int:
    """P: the longest stretch of rCRS that matches itself, allowing one
    mismatch, at any shift from 1 to _REPEAT_SHIFT_LIMIT bases."""
    import numpy as np

    bases = np.frombuffer(pinned_sequences()[0].encode("ascii"), dtype=np.uint8)
    longest = 0
    for shift in range(1, _REPEAT_SHIFT_LIMIT + 1):
        mismatches = np.flatnonzero(bases[:-shift] != bases[shift:])
        bounds = np.concatenate(([-1], mismatches, [len(bases) - shift]))
        if len(bounds) > 2:
            longest = max(longest, int((bounds[2:] - bounds[:-2] - 1).max()))
        else:
            longest = max(longest, len(bases) - shift)
    return longest


def _event_cost(variant: MtVariant) -> int:
    """WFA cost of applying one event on its own (an upper bound)."""
    ref, alt = variant.ref, variant.alt
    common = min(len(ref), len(alt))
    changed = sum(x != y for x, y in zip(ref[:common], alt[:common], strict=True))
    gap = abs(len(ref) - len(alt))
    return _WFA_MISMATCH * changed + (
        _WFA_GAP_OPEN + _WFA_GAP_EXTEND * gap if gap else 0
    )


def _rebuild_range(
    reference: str, variants: Sequence[MtVariant], start: int, end: int
) -> str:
    """rCRS positions start..end of a haplotype whose events there lie inside."""
    pieces: list[str] = []
    position = start
    for variant in variants:
        first, last = _event_span(variant)
        if last < start or first > end:
            continue
        pieces.append(reference[position - 1 : first - 1])
        pieces.append(variant.alt)
        position = last + 1
    pieces.append(reference[position - 1 : end])
    return "".join(pieces)


def distance_lower_bound(
    sample_events: Sequence[MtVariant], published_events: Sequence[MtVariant]
) -> int:
    """A lower bound on the counted distance between two filtered haplotypes.

    U, the cost of applying the differing events one by one, bounds the
    optimal alignment cost. Differing events are clustered when closer than
    U + 2R + 1 bases, with R = P + 1 and P from repeat_span(). Each cluster's
    window reaches R bases beyond it, grown until no event straddles its
    edge. Where the two haplotypes differ inside a window, an optimal
    alignment has a counted difference there: on the diagonal at both edges
    with none inside, the windows would be equal; off the diagonal at an
    edge, the path has a gap within R bases or aligns more than P bases of
    rCRS against a shifted copy, which must mismatch. A gap run long enough
    to reach two windows would cost more than U. See
    docs/mitochondrial-comparison.md.
    """
    sample_set, published_set = set(sample_events), set(published_events)
    differing = sorted(sample_set ^ published_set)
    if not differing:
        return 0
    upper = sum(map(_event_cost, differing))
    if upper > _REPEAT_SHIFT_LIMIT:
        return 0
    reference = pinned_sequences()[0]
    near = repeat_span() + 1
    separation = upper + 2 * near + 1
    spans = sorted(_event_span(v) for v in sample_set | published_set)
    windows: list[list[int]] = []
    for variant in differing:
        first, last = _event_span(variant)
        if windows and first - windows[-1][1] <= separation:
            windows[-1][1] = max(windows[-1][1], last)
        else:
            windows.append([first, last])
    for window in windows:
        window[0] = max(1, window[0] - near)
        window[1] = min(len(reference), window[1] + near)
        changed = True
        while changed:
            changed = False
            for first, last in spans:
                if (
                    first <= window[1]
                    and last >= window[0]
                    and (first < window[0] + near or last > window[1] - near)
                ):
                    start = max(1, min(window[0], first - near))
                    end = min(len(reference), max(window[1], last + near))
                    if [start, end] != window:
                        window[0], window[1] = start, end
                        changed = True
    merged: list[list[int]] = []
    for window in sorted(windows):
        if merged and window[0] - merged[-1][1] <= upper + 1:
            merged[-1][1] = max(merged[-1][1], window[1])
        else:
            merged.append(window)
    sample_sorted = sorted(sample_set)
    published_sorted = sorted(published_set)
    return sum(
        _rebuild_range(reference, sample_sorted, start, end)
        != _rebuild_range(reference, published_sorted, start, end)
        for start, end in merged
    )


def _filtered(
    reference: str,
    variants: Sequence[MtVariant],
    compared: frozenset[int],
    uncalled: frozenset[int],
    footprints: dict[MtVariant, frozenset[int]],
) -> tuple[MtVariant, ...]:
    kept = []
    for variant in variants:
        footprint = footprints.get(variant)
        if footprint is None:
            footprint = footprints[variant] = _event_footprint(reference, variant)
        if footprint <= compared and not footprint & uncalled:
            kept.append(variant)
    return tuple(kept)


def rank_closest(
    sample: MtSampleHaplotype,
    published: Iterable[MtPublishedMitogenome],
    top: int = MT_CLOSEST_DEFAULT_TOP,
    *,
    prune: bool = True,
) -> MtClosestReport:
    """Top ``top`` records by distance, keeping every tie at the cutoff.

    Records with the same filtered events are aligned once. Groups are
    taken in order of their number of differing events, and a group whose
    lower bound exceeds the current Nth distance is not aligned: it can't
    enter the result, so pruning never changes it.
    """
    if top < 1:
        raise ValueError("--closest needs a positive number of records")
    fraction = require_enough_evidence(sample)
    reference = pinned_sequences()[0]
    mixed = frozenset(
        p
        for site in sample.mixed_sites
        for p in range(site.position, site.position + len(site.ref))
    )
    compared = comparison_positions(
        sample.callable_positions,
        range(1, len(reference) + 1),
        excluded=MT_COMPARISON_EXCLUDED_POSITIONS | mixed,
    )
    sample_events = _check_events(sample.variants)
    footprints: dict[MtVariant, frozenset[int]] = {}
    groups: dict[
        tuple[tuple[MtVariant, ...], tuple[MtVariant, ...]],
        list[MtPublishedMitogenome],
    ] = {}
    for record in published:
        uncalled = record.uncalled_positions
        key = (
            _filtered(reference, sample_events, compared, uncalled, footprints),
            _filtered(
                reference,
                _check_events(record.variants),
                compared,
                uncalled,
                footprints,
            ),
        )
        groups.setdefault(key, []).append(record)
    ordered = sorted(
        groups.items(),
        key=lambda item: (len(set(item[0][0]) ^ set(item[0][1])), item[0]),
    )
    best: list[int] = []  # the `top` smallest distances found, with repeats
    matches: list[MtClosestMatch] = []
    for (sample_kept, published_kept), records in ordered:
        if (
            prune
            and len(best) >= top
            and distance_lower_bound(sample_kept, published_kept) > best[top - 1]
        ):
            continue
        differences = _compare_filtered(reference, sample_kept, published_kept)
        for record in records:
            matches.append(
                MtClosestMatch(
                    record.accession,
                    record.haplogroup,
                    len(differences),
                    len(compared) - len(compared & record.uncalled_positions),
                    differences,
                )
            )
            bisect.insort(best, len(differences))
        del best[top:]
    matches.sort(key=lambda match: (match.distance, match.accession))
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
