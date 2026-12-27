"""Rank published mitogenomes by distance to a sample on comparable positions.

Method: filter, then exact WFA on every distinct record, then parallel.

1. Excluded positions are the Marshall 2020 mask, the 3107 placeholder, the
   sample's uncalled and mixed sites and each record's own uncalled
   positions. Multi-base substitutions are split per base. Every
   substitution at an excluded position, and every indel touching one under
   any equivalent placement, is dropped from both sides. So is every indel
   of a kind the sample's caller doesn't look for.
2. The remaining events are applied to the bundled rCRS and the two full
   sequences are aligned with an exact gap-affine wavefront alignment.
3. Distance counts one per substitution and one per gap run, from the
   traceback, in rCRS coordinates. Records with the same filtered events
   are aligned once; groups run across a process pool.
"""

from __future__ import annotations

import contextlib
import math
import multiprocessing
import sys
from collections.abc import Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from functools import lru_cache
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
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences
from wgsextract_cli.core.utils import WGSExtractError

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


IndelKind = Literal["insertion", "deletion"]
INDEL_KINDS: frozenset[IndelKind] = frozenset({"insertion", "deletion"})
# ``lineage mt`` runs mutserve with --deletions, not its beta --insertions.
MUTSERVE_UNASSESSED: frozenset[IndelKind] = frozenset({"insertion"})


@dataclass(frozen=True)
class MtMixedSite:
    """A heteroplasmic or mixed sample call, listed but not ranked."""

    position: int
    ref: str
    alt: str
    # None when a VCF or consensus gives a mixed genotype but no fraction.
    allele_fraction: float | None


@dataclass(frozen=True)
class MtSampleHaplotype:
    """Homoplasmic normalized events plus explicit evidence about the sample."""

    variants: tuple[MtVariant, ...]
    callable_positions: frozenset[int]
    mixed_sites: tuple[MtMixedSite, ...] = ()
    # Indels the caller never looked for: their absence isn't evidence.
    unassessed: frozenset[IndelKind] = frozenset()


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
    # A substitution is at, and a gap run follows, the ``index``-th base
    # inserted after ``position`` (0: the reference base itself).
    index: int = 0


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


def _origin_index(variants: Sequence[MtVariant], index: int) -> tuple[int, int]:
    """rCRS origin of haplotype base ``index`` (0-based): ``(position, 0)``
    for a reference-derived base, ``(position, k)`` for the k-th base
    inserted after ``position`` (0 before the first base)."""
    position, start = 1, 0
    for variant in variants:
        first, last = _event_span(variant)
        if index < start + first - position:
            return position + index - start, 0
        start += first - position
        offset = index - start
        if offset < len(variant.alt):
            extra = len(variant.alt) - len(variant.ref)
            if (
                extra > 0
                and variant.alt.endswith(variant.ref)
                and variant.alt[0] != variant.ref[0]
            ):
                # A right-anchored insertion (``3108 T AT``) sits before
                # ``first``; its inserted bases follow the position before.
                if offset < extra:
                    return first - 1, offset + 1
                return first + offset - extra, 0
            # A right-anchored deletion (``1 GA A``) keeps its last REF base.
            if (
                len(variant.alt) < len(variant.ref)
                and variant.ref.endswith(variant.alt)
                and variant.ref[0] != variant.alt[0]
            ):
                return first + len(variant.ref) - len(variant.alt) + offset, 0
            if offset < len(variant.ref):
                return first + offset, 0
            return last, offset - len(variant.ref) + 1
        start += len(variant.alt)
        position = last + 1
    return position + index - start, 0


def _origin(variants: Sequence[MtVariant], index: int) -> int:
    """rCRS position of haplotype base ``index``; an inserted base maps to
    the reference position before it."""
    return _origin_index(variants, index)[0]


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
                position, inserted = _origin_index(sample_events, i)
                found.append(
                    MtDifference(
                        position, "substitution", sample[i], published[j], inserted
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
        # A gap run is reported after the aligned column before it, with the
        # bases exactly as aligned, so the label is one consistent placement:
        # the other side's rCRS position of that column (0 at the start).
        before = columns[index - 1] if index else None
        if j is None:
            bases = "".join(sample[c[0]] for c in run if c[0] is not None)
            anchor = before[1] if before is not None else None
            position, inserted = (
                (0, 0) if anchor is None else _origin_index(published_events, anchor)
            )
            found.append(MtDifference(position, "insertion", bases, "-", inserted))
        else:
            bases = "".join(published[c[1]] for c in run if c[1] is not None)
            anchor = before[0] if before is not None else None
            position, inserted = (
                (0, 0) if anchor is None else _origin_index(sample_events, anchor)
            )
            found.append(MtDifference(position, "deletion", "-", bases, inserted))
        index = end
    return found


def _event_footprint(reference: str, variant: MtVariant) -> frozenset[int]:
    """rCRS positions an event touches under every equivalent placement.

    Substitutions: the changed positions. Deletions: the deleted positions
    of every placement sliding through a repeat. Insertions: every anchor,
    the reference position just before the inserted bases (position 1 for
    an insertion before the first base). Anything else (complex
    replacements): its REF positions.
    """
    position, ref, alt = variant
    if len(ref) == len(alt):
        return frozenset(position + i for i in range(len(ref)) if ref[i] != alt[i])
    deleted: tuple[int, int] | None = None  # first deleted position, length
    inserted: tuple[int, str] | None = None  # anchor before, inserted bases
    if len(alt) == 1 and ref[0] == alt[0]:
        deleted = (position + 1, len(ref) - 1)
    elif len(alt) == 1 and ref[-1] == alt[0]:
        # Right-anchored (``1 GA A``): the deleted bases come first.
        deleted = (position, len(ref) - 1)
    elif len(ref) == 1 and alt[0] == ref:
        inserted = (position, alt[1:])
    elif len(ref) == 1 and alt[-1] == ref:
        # Right-anchored (``3108 T AT``): inserted before position, so the
        # anchor is the position before it (3107).
        inserted = (position - 1, alt[:-1])
    if deleted is not None:
        first, length = deleted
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
    if inserted is not None:
        anchors = {inserted[0]}
        anchor, bases = inserted
        while anchor < len(reference) and reference[anchor] == bases[0]:
            anchor, bases = anchor + 1, bases[1:] + bases[0]
            anchors.add(anchor)
        anchor, bases = inserted
        while anchor > 1 and reference[anchor - 1] == bases[-1]:
            anchor, bases = anchor - 1, bases[-1] + bases[:-1]
            anchors.add(anchor)
        # Before the first base there is no left anchor; callability is
        # tested at its right anchor, position 1.
        return frozenset(max(anchor, 1) for anchor in anchors)
    return frozenset(range(position, position + len(ref)))


def _split_substitutions(variants: Sequence[MtVariant]) -> tuple[MtVariant, ...]:
    """Equal-length alleles as one substitution per changed base, so an
    excluded base can't take a callable one with it."""
    split: list[MtVariant] = []
    for variant in variants:
        if len(variant.ref) == len(variant.alt) > 1:
            split.extend(
                MtVariant(variant.position + i, r, a)
                for i, (r, a) in enumerate(zip(variant.ref, variant.alt, strict=True))
                if r != a
            )
        else:
            split.append(variant)
    return tuple(split)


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
    ordered = tuple(sorted(_split_substitutions(variants)))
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


def _indel_kind(variant: MtVariant) -> IndelKind | None:
    if len(variant.ref) == len(variant.alt):
        return None
    return "insertion" if len(variant.alt) > len(variant.ref) else "deletion"


def _filtered(
    reference: str,
    variants: Sequence[MtVariant],
    compared: frozenset[int],
    uncalled: frozenset[int],
    footprints: dict[MtVariant, frozenset[int]],
    unassessed: frozenset[IndelKind],
) -> tuple[MtVariant, ...]:
    kept = []
    for variant in variants:
        if _indel_kind(variant) in unassessed:
            continue
        footprint = footprints.get(variant)
        if footprint is None:
            footprint = footprints[variant] = _event_footprint(reference, variant)
        if footprint <= compared and not footprint & uncalled:
            kept.append(variant)
    return tuple(kept)


@lru_cache(maxsize=64)
def _rebuild_cached(events: tuple[MtVariant, ...]) -> str:
    """The sample's filtered events repeat across groups; rebuild them once."""
    return _rebuild(pinned_sequences()[0], events)


def _align_group(
    key: tuple[tuple[MtVariant, ...], tuple[MtVariant, ...]],
) -> tuple[MtDifference, ...]:
    """Exact WFA differences for one group of records (picklable for pools)."""
    sample_events, published_events = key
    if sample_events == published_events:
        return ()
    sample_sequence = _rebuild_cached(sample_events)
    published_sequence = _rebuild(pinned_sequences()[0], published_events)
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


# concurrent.futures and multiprocessing wait on worker handles with
# WaitForMultipleObjects on Windows, which caps a pool at 61 processes.
_WINDOWS_MAX_WORKERS = 61
# Groups per task: bounds the work between cancellation checks.
_GROUPS_PER_TASK = 16


def pool_size(workers: int, groups: int, platform: str = sys.platform) -> int:
    """Processes to start: the resolved budget, no more than the groups and,
    on Windows, no more than the executor limit."""
    size = max(1, min(workers, groups))
    return min(size, _WINDOWS_MAX_WORKERS) if platform == "win32" else size


def _align_batch(
    keys: list[tuple[tuple[MtVariant, ...], tuple[MtVariant, ...]]],
) -> list[tuple[MtDifference, ...]]:
    return [_align_group(key) for key in keys]


def _align_groups(
    keys: list[tuple[tuple[MtVariant, ...], tuple[MtVariant, ...]]],
    workers: int,
) -> list[tuple[MtDifference, ...]]:
    """Exact differences for every group, in order, checking for a stop or
    cancel request between groups (serial) or every 0.1 s (pool)."""
    size = pool_size(workers, len(keys))
    if size <= 1:
        results = []
        for key in keys:
            checkpoint()
            results.append(_align_group(key))
        return results
    batches = [
        keys[start : start + _GROUPS_PER_TASK]
        for start in range(0, len(keys), _GROUPS_PER_TASK)
    ]
    # spawn: the same start method on every platform, and no fork of a
    # multi-threaded parent.
    executor = ProcessPoolExecutor(
        max_workers=size,
        mp_context=multiprocessing.get_context("spawn"),
        max_tasks_per_child=None,
    )
    finished: dict[int, list[tuple[MtDifference, ...]]] = {}
    try:
        futures = {
            executor.submit(_align_batch, batch): index
            for index, batch in enumerate(batches)
        }
        pending = set(futures)
        while pending:
            checkpoint()
            done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for future in done:
                # The first worker error re-raises here, before the rest.
                finished[futures[future]] = future.result()
        checkpoint()
    except BrokenProcessPool as error:
        _stop_workers(executor)
        raise WGSExtractError(
            "A --closest worker process ended unexpectedly; no ranking was made."
        ) from error
    except BaseException:
        # A stop, a cancel or a worker error: drop queued work and end the
        # running workers now rather than after their tasks.
        _stop_workers(executor)
        raise
    executor.shutdown(wait=True)
    return [result for index in sorted(finished) for result in finished[index]]


def _stop_workers(executor: ProcessPoolExecutor) -> None:
    """Cancel queued work, end running workers and reap them."""
    # The executor keeps its worker processes only in this private mapping.
    processes = list((getattr(executor, "_processes", None) or {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        if process.is_alive() and process.pid is not None:
            with contextlib.suppress(ProcessLookupError, ValueError):
                # multiprocessing handles Windows access-denied errors when
                # the worker exits between is_alive() and termination.
                process.terminate()
    for process in processes:
        process.join(timeout=5)


def rank_closest(
    sample: MtSampleHaplotype,
    published: Iterable[MtPublishedMitogenome],
    top: int = MT_CLOSEST_DEFAULT_TOP,
    *,
    workers: int = 1,
) -> MtClosestReport:
    """Top ``top`` records by distance, keeping every tie at the cutoff.

    Every record gets the exact WFA distance. Records whose filtered events
    match are one group and are aligned once, since identical event sets
    rebuild identical sequences; groups run on ``workers`` processes.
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
            _filtered(
                reference,
                sample_events,
                compared,
                uncalled,
                footprints,
                sample.unassessed,
            ),
            _filtered(
                reference,
                _check_events(record.variants),
                compared,
                uncalled,
                footprints,
                sample.unassessed,
            ),
        )
        groups.setdefault(key, []).append(record)
    keys = list(groups)
    results = _align_groups(keys, workers)
    matches = [
        MtClosestMatch(
            record.accession,
            record.haplogroup,
            len(differences),
            len(compared) - len(compared & record.uncalled_positions),
            differences,
        )
        for key, differences in zip(keys, results, strict=True)
        for record in groups[key]
    ]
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
    Insertions are unassessed, so none counts as a difference.
    """
    callable_positions = {
        position
        for position, reads in evidence.reads.items()
        if reads.depth >= MIN_DEPTH
    }
    events: list[tuple[int, str, str]] = []
    mixed: list[MtMixedSite] = []
    for position, calls in sorted(evidence.calls.items()):
        for call in calls:
            if not call.passed or call.level is None:
                callable_positions.difference_update(
                    range(position, position + len(call.ref))
                )
            elif call.level >= HOMOPLASMIC_LEVEL:
                events.append((position, call.ref, call.alt))
            elif call.level >= SUPPORTED_LEVEL:
                mixed.append(MtMixedSite(position, call.ref, call.alt, call.level))
    return assemble_sample(
        callable_positions, events, mixed, "mutserve", MUTSERVE_UNASSESSED
    )


def assemble_sample(
    callable_positions: Iterable[int],
    events: Iterable[tuple[int, str, str]],
    mixed: Iterable[MtMixedSite],
    source: str,
    unassessed: frozenset[IndelKind] = frozenset(),
) -> MtSampleHaplotype:
    """A ranking input from homoplasmic VCF-style ``events`` on the rCRS.

    An event normalization rejects makes its positions uncalled; ``source``
    names the caller when two events can't both be kept.
    """
    evidence = set(callable_positions)
    variants: list[tuple[MtVariant, int]] = []
    for position, ref, alt in events:
        try:
            variants.append((normalize_variant(position, ref, alt), position))
        except MtPlaceholderVariantError:
            continue
        except ValueError:
            evidence.difference_update(range(position, position + len(ref)))
    variants.sort()
    for (previous, previous_call), (current, current_call) in pairwise(variants):
        if current.position <= _event_span(previous)[1]:
            raise MtSampleEventConflictError(
                f"{source} calls at {previous_call} and {current_call} normalize to "
                f"the same or overlapping rCRS events ({previous.position} "
                f"{previous.ref}>{previous.alt}, {current.position} "
                f"{current.ref}>{current.alt}); the sample's haplotype can't be "
                "rebuilt without losing one of them."
            )
    return MtSampleHaplotype(
        tuple(variant for variant, _ in variants),
        frozenset(evidence),
        tuple(mixed),
        unassessed,
    )
