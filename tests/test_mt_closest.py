"""Closest published mitogenome ranking on rebuilt, aligned haplotypes."""

import random

import pytest

from wgsextract_cli.core.mt_closest import (
    MtClosestInsufficientEvidenceError,
    MtDifference,
    MtMixedSite,
    MtPublishedMitogenome,
    MtSampleHaplotype,
    compare_haplotypes,
    rank_closest,
)
from wgsextract_cli.core.mt_comparison_filters import MT_COMPARISON_EXCLUDED_POSITIONS
from wgsextract_cli.core.mt_variant_normalization import (
    MtVariant,
    normalize_notation,
)
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences

RCRS = pinned_sequences()[0]
ALL_POSITIONS = frozenset(range(1, len(RCRS) + 1))
COMPARED = ALL_POSITIONS - MT_COMPARISON_EXCLUDED_POSITIONS


def deletion(start: int, end: int) -> MtVariant:
    """Delete rCRS start..end at that exact (not normalized) placement."""
    return MtVariant(start - 1, RCRS[start - 2 : end], RCRS[start - 2])


def sample(*tokens: str, callable_positions=ALL_POSITIONS, mixed=()):
    return MtSampleHaplotype(
        normalize_notation(tokens), frozenset(callable_positions), tuple(mixed)
    )


def record(accession: str, *tokens: str) -> MtPublishedMitogenome:
    return MtPublishedMitogenome(accession, "H1", normalize_notation(tokens))


def test_5747del_and_5752del_are_the_same_haplotype() -> None:
    assert RCRS[5746:5752] == "AAAAAA"
    left = normalize_notation(["5747del"])
    assert compare_haplotypes(left, [deletion(5752, 5752)], COMPARED) == ()
    assert compare_haplotypes(left, normalize_notation(["5752del"]), COMPARED) == ()


@pytest.mark.parametrize(
    ("substitution", "deleted", "inserted_after"),
    [(310, 310, 315), (16189, 16189, 16193)],
)
def test_repeat_tract_decompositions_do_not_count(
    substitution: int, deleted: int, inserted_after: int
) -> None:
    # A T between two C runs becoming C equals deleting that T and adding C.
    assert RCRS[substitution - 1] == "T" and RCRS[inserted_after - 1] == "C"
    as_substitution = normalize_notation([f"{substitution}C"])
    as_indels = (
        deletion(deleted, deleted),
        MtVariant(inserted_after, "C", "CC"),
    )
    assert compare_haplotypes(as_substitution, as_indels, COMPARED) == ()
    shorter = (deletion(deleted, deleted),)
    assert len(compare_haplotypes(as_substitution, shorter, COMPARED)) == 1


def test_indel_run_counts_once_and_substitution_once() -> None:
    differences = compare_haplotypes(
        normalize_notation(["73G"]),
        normalize_notation(["8001-8003del"]),
        COMPARED,
    )
    assert differences == (
        MtDifference(73, "substitution", "G", "A"),
        MtDifference(8001, "insertion", RCRS[8000:8003], "-"),
    )


def test_mask_exclusion_on_both_sides() -> None:
    # 11778 and 9205-9206 are Marshall positions; 3107 is the placeholder.
    published = (*normalize_notation(["11778A"]), deletion(9205, 9206))
    assert compare_haplotypes((), published, COMPARED) == ()
    assert compare_haplotypes(published, (), COMPARED) == ()
    partly_masked = (deletion(9206, 9208),)
    assert len(compare_haplotypes((), partly_masked, COMPARED)) == 1
    uncalled = COMPARED - {73}
    assert compare_haplotypes((), normalize_notation(["73G"]), uncalled) == ()


def test_callable_threshold_refuses_with_measured_percentage() -> None:
    unmasked = sorted(ALL_POSITIONS - MT_COMPARISON_EXCLUDED_POSITIONS)
    callable_positions = unmasked[: int(len(unmasked) * 0.9)]
    with pytest.raises(MtClosestInsufficientEvidenceError, match=r"90\.00%"):
        rank_closest(sample(callable_positions=callable_positions), [record("A1")])
    enough = unmasked[: int(len(unmasked) * 0.96)]
    assert rank_closest(sample(callable_positions=enough), [record("A1")]).matches


def test_heteroplasmic_sites_are_listed_not_counted() -> None:
    mixed = MtMixedSite(16129, "G", "A", 0.4)
    report = rank_closest(sample(mixed=[mixed]), [record("A1", "16129A")])
    assert report.mixed_sites == (mixed,)
    assert report.matches[0].distance == 0
    assert report.matches[0].compared_positions == len(COMPARED) - 1


def test_ties_at_cutoff_are_kept_in_accession_order() -> None:
    published = [
        record("E5", "73G", "1005C"),
        record("C3", "73G"),
        record("A1"),
        record("D4", "1005C"),
        record("B2", "8005C"),
    ]
    report = rank_closest(sample(), published, top=2)
    assert [(m.accession, m.distance) for m in report.matches] == [
        ("A1", 0),
        ("B2", 1),
        ("C3", 1),
        ("D4", 1),
    ]
    shuffled = published[:]
    random.Random(2167).shuffle(shuffled)
    assert rank_closest(sample(), shuffled, top=2) == report


def test_small_synthetic_reference_set() -> None:
    query = sample("73G", "263G", "310C", "5752del", "16189C")
    published = [
        record("MT001", "73G", "263G", "309.1C", "5747del", "16189C"),
        record("MT002", "73G", "263G", "310C", "5747del", "16189C", "11778A"),
        record("MT003", "263G", "310C"),
        record("MT004", "73G", "263G", "310C", "5747del", "16189C", "8001-8002del"),
    ]
    report = rank_closest(query, published, top=2)
    assert report.callable_fraction == 1.0
    assert [(m.accession, m.distance) for m in report.matches] == [
        ("MT002", 0),
        ("MT001", 1),
        ("MT004", 1),
    ]
    assert report.matches[2].differences == (
        MtDifference(8001, "insertion", RCRS[8000:8002], "-"),
    )
    assert rank_closest(query, published[2:3]).matches[0].distance == 3


def test_record_uncalled_positions_are_excluded_on_both_sides() -> None:
    published = MtPublishedMitogenome(
        "A1", "H1", normalize_notation(["73G"]), frozenset({16519})
    )
    report = rank_closest(sample("16519C"), [published])
    assert report.matches[0].distance == 1
    assert report.matches[0].compared_positions == len(COMPARED) - 1
