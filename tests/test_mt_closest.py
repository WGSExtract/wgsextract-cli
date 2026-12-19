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
    normalize_variant,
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
    with pytest.raises(
        MtClosestInsufficientEvidenceError, match=r"14,828 of 16,476 .*\(89\.99%\)"
    ):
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


def _tame(a: str, b: str) -> tuple[str, str]:
    """No excluded bases on either side."""
    return "0" * len(a), "0" * len(b)


def _full_cost(a: str, b: str) -> int:
    """Reference Gotoh cost over the whole matrix, independent of _align."""
    from wgsextract_cli.core import mt_closest

    return mt_closest._align_in_band(a, b, *_tame(a, b), max(len(a), len(b)))[1]


def _path_cost(a: str, b: str, columns) -> int:
    from wgsextract_cli.core import mt_closest

    cost, previous = 0, None
    for i, j in columns:
        kind = "a" if j is None else "b" if i is None else "m"
        if kind == "m":
            cost += 0 if a[i] == b[j] else mt_closest._MISMATCH_COST
        elif kind == previous:
            cost += mt_closest._GAP_EXTEND_COST
        else:
            cost += mt_closest._GAP_OPEN_COST
        previous = kind
    return cost


def test_long_indel_widens_the_band_to_the_exact_alignment() -> None:
    from wgsextract_cli.core import mt_closest

    a = RCRS[999:1199]
    b = RCRS[999:1039] + RCRS[1159:1199] + RCRS[1039:1159]
    # A 120-base move is far outside the starting band of 32 diagonals.
    assert not mt_closest._align_in_band(a, b, *_tame(a, b), mt_closest._BAND_SLACK)[
        2
    ] or (
        mt_closest._align_in_band(a, b, *_tame(a, b), mt_closest._BAND_SLACK)[1]
        > _full_cost(a, b)
    )
    columns = mt_closest._align(a, b, *_tame(a, b))
    assert _path_cost(a, b, columns) == _full_cost(a, b)


def test_banded_alignment_matches_full_alignment_on_random_windows() -> None:
    from wgsextract_cli.core import mt_closest

    rng = random.Random(2167)
    for _ in range(150):
        start = rng.randrange(1, 16000)
        a = RCRS[start : start + rng.randrange(20, 160)]
        b = list(a)
        for _ in range(rng.randrange(1, 8)):
            at = rng.randrange(len(b) + 1)
            edit = rng.choice("sdi")
            size = rng.choice((1, 1, 2, 5, 40))
            if edit == "s" and at < len(b):
                b[at] = rng.choice("ACGT")
            elif edit == "d":
                del b[at : at + size]
            elif edit == "i":
                b[at:at] = rng.choices("ACGT", k=size)
        b_text = "".join(b) or "A"
        columns = mt_closest._align(a, b_text, *_tame(a, b_text))
        assert _path_cost(a, b_text, columns) == _full_cost(a, b_text)


def test_sample_from_mutserve_evidence_uses_depth_and_levels() -> None:
    from wgsextract_cli.core.mt_closest import sample_from_evidence
    from wgsextract_cli.core.mt_heteroplasmy import Call, Evidence, Reads

    def reads(depth: int) -> Reads:
        return Reads("A", depth // 2, depth - depth // 2, {}, {})

    def call(ref: str, alt: str, level: float | None, passed: bool = True) -> Call:
        return Call(ref, alt, "1", level, 200, passed, 0)

    evidence = Evidence(
        calls={
            73: [call("A", "G", 0.99)],
            16129: [call("G", "A", 0.40)],
            150: [call("C", "T", 0.05)],
            200: [call("A", "G", None)],
            1000: [call("T", "C", 0.97, passed=False)],
        },
        reads={p: reads(150) for p in range(1, 2001)} | {2000: reads(99)},
    )
    built = sample_from_evidence(evidence)
    assert built.variants == normalize_notation(["73G"])
    assert built.mixed_sites == (MtMixedSite(16129, "G", "A", 0.40),)
    assert built.callable_positions == frozenset(range(1, 2000)) - {200, 1000}


def test_lineage_closest_writes_ranking_and_skipped_records(
    tmp_path, monkeypatch
) -> None:
    from wgsextract_cli.commands._lineage import closest
    from wgsextract_cli.core import mitoleaf
    from wgsextract_cli.core import mt_heteroplasmy as mt

    monkeypatch.setattr(mt, "load_evidence", lambda calls, raw: object())
    monkeypatch.setattr(closest, "sample_from_evidence", lambda evidence: sample("73G"))
    monkeypatch.setattr(mitoleaf, "ensure_table", lambda library: tmp_path / "t")
    monkeypatch.setattr(
        mitoleaf,
        "read_records",
        lambda path: mitoleaf.MitoleafRecords(
            (record("B2", "73G"), record("A1")),
            (mitoleaf.SkippedRecord("C3", "Overlapping"),),
        ),
    )
    details, outputs = closest.rank([], mt.RCRS, tmp_path, 1, None)
    assert [role for _, role in outputs] == [
        closest.SKIPPED_ROLE,
        closest.MATCHES_ROLE,
    ]
    assert (
        (tmp_path / closest.MATCHES)
        .read_text()
        .splitlines()[1]
        .startswith("B2\tH1\t0\t")
    )
    assert (tmp_path / closest.SKIPPED).read_text() == (
        "accession\treason\nC3\tOverlapping\n"
    )
    assert details["records_skipped"] == 1
    assert [m["accession"] for m in details["matches"]] == ["B2"]


@pytest.mark.parametrize("sample_has_changes", [True, False])
def test_clustered_excluded_substitutions_cannot_pull_a_gap(
    sample_has_changes: bool,
) -> None:
    # 304A 306A 308A in the 303-309 C tract: three substitutions cost more
    # than two opposing gaps, but all three positions are excluded.
    changed = normalize_notation(["304A", "306A", "308A"])
    sides = (changed, ()) if sample_has_changes else ((), changed)
    assert compare_haplotypes(*sides, COMPARED - {304, 306, 308}) == ()
    mixed = [MtMixedSite(p, "C", "A", 0.5) for p in (304, 306, 308)]
    report = rank_closest(sample(mixed=mixed), [record("A1", "304A", "306A", "308A")])
    assert report.matches[0].distance == 0


def test_masked_inversion_substitutions_do_not_count() -> None:
    inversion = normalize_notation(["3902G", "3904A", "3905A", "3906G", "3908T"])
    assert compare_haplotypes((), inversion, COMPARED) == ()
    assert compare_haplotypes(inversion, (), COMPARED) == ()


def test_separate_windows_keep_substitutions_counted_once_each() -> None:
    # Two substitution pairs 50 bases apart: a deletion plus an insertion
    # over the whole interval must not replace four substitutions.
    pairs = normalize_notation(
        [f"{p}{'G' if RCRS[p - 1] != 'G' else 'A'}" for p in (73, 74, 124, 125)]
    )
    differences = compare_haplotypes(pairs, (), COMPARED)
    assert [(d.position, d.kind) for d in differences] == [
        (73, "substitution"),
        (74, "substitution"),
        (124, "substitution"),
        (125, "substitution"),
    ]


# Low-complexity tracts where equivalent indel placements slide furthest.
_TRACTS = ((303, 315), (16184, 16193), (514, 524), (5747, 5752), (9205, 9206))
WINDOW_PROPERTY_SEED = 21672
WINDOW_PROPERTY_CASES = 500


def _random_events(rng: random.Random, low: int, high: int) -> tuple[MtVariant, ...]:
    events: dict[MtVariant, None] = {}
    for _ in range(rng.randrange(1, 7)):
        nearby = [t for t in _TRACTS if low <= t[0] and t[1] <= high]
        if nearby and rng.random() < 0.7:
            tract = rng.choice(nearby)
            p = rng.randrange(max(low, tract[0] - 2), min(high, tract[1] + 2) + 1)
        else:
            p = rng.randrange(low, high + 1)
        edit = rng.choice("sdi")
        if edit == "s":
            alt = rng.choice([b for b in "ACGT" if b != RCRS[p - 1]])
            variant = MtVariant(p, RCRS[p - 1], alt)
        elif edit == "d":
            end = p + rng.choice((0, 0, 1, 2, 3))
            variant = MtVariant(p - 1, RCRS[p - 2 : end], RCRS[p - 2])
        else:
            unit = rng.choice(("C", "A", "CA", "T", RCRS[p - 1]))
            variant = MtVariant(p, RCRS[p - 1], RCRS[p - 1] + unit * rng.choice((1, 2)))
        events[normalize_variant(*variant)] = None
    return tuple(events)


def test_windowed_comparison_matches_one_window_over_all_events() -> None:
    """Windowed distance equals one alignment over all events plus 200 bp.

    500 random haplotype pairs, most with events in the low-complexity
    tracts, are compared both ways; the seed and count are fixed above.
    """
    from wgsextract_cli.core import mt_closest

    rng = random.Random(WINDOW_PROPERTY_SEED)
    compared_cases = 0
    while compared_cases < WINDOW_PROPERTY_CASES:
        center = rng.choice([(t[0] + t[1]) // 2 for t in _TRACTS] + [2200, 12000])
        low, high = max(3, center - 120), min(len(RCRS) - 5, center + 120)
        sides = (_random_events(rng, low, high), _random_events(rng, low, high))
        try:
            sides = tuple(mt_closest._check_events(side) for side in sides)
        except ValueError:
            continue
        compared_cases += 1
        compared = COMPARED - frozenset(rng.sample(range(low, high + 1), 3))
        windowed = compare_haplotypes(*sides, compared)
        spans = [mt_closest._event_span(v) for side in sides for v in side]
        start = max(1, min(s for s, _ in spans) - 200)
        end = min(len(RCRS), max(e for _, e in spans) + 200)
        segments = [mt_closest._segment(RCRS, side, start, end) for side in sides]
        columns = mt_closest._align(
            segments[0][0],
            segments[1][0],
            mt_closest._wildcards(segments[0][1], compared),
            mt_closest._wildcards(segments[1][1], compared),
        )
        whole = mt_closest._differences(*segments, compared, columns)
        assert len(windowed) == len(whole), (sides, windowed, whole)


def test_multi_base_insertion_dropped_at_its_excluded_anchor() -> None:
    insertion = normalize_notation(["309.1C", "309.2C"])
    assert compare_haplotypes(insertion, (), COMPARED - {309}) == ()
    assert compare_haplotypes((), insertion, COMPARED - {309}) == ()
    assert len(compare_haplotypes(insertion, (), COMPARED)) == 1


def test_right_anchored_deletion_keeps_the_surviving_base_origin() -> None:
    from wgsextract_cli.core import mt_closest

    bases, origins = mt_closest._segment(RCRS, [MtVariant(1, RCRS[:2], RCRS[1])], 1, 4)
    assert bases == RCRS[1:4]
    assert origins == [(2, 0), (3, 0), (4, 0)]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Two one-base deletions in the 5747-5752 A run both become 5746 GA>G.
        ((5747, "AA", "A"), (5751, "AA", "A")),
        # Different deletions in the 303-309 C run overlap once left-aligned.
        ((303, "CC", "C"), (307, "CCC", "C")),
    ],
)
def test_sample_events_that_collide_after_normalization_fail_loudly(
    first, second
) -> None:
    from wgsextract_cli.core.mt_closest import (
        MtSampleEventConflictError,
        sample_from_evidence,
    )
    from wgsextract_cli.core.mt_heteroplasmy import Call, Evidence

    evidence = Evidence(
        calls={
            position: [Call(ref, alt, "1", 0.99, 200, True, 0)]
            for position, ref, alt in (first, second)
        },
        reads={},
    )
    with pytest.raises(MtSampleEventConflictError, match=str(first[0])):
        sample_from_evidence(evidence)


def test_insufficient_evidence_shows_shortfall_below_threshold() -> None:
    error = MtClosestInsufficientEvidenceError(15_652, 16_476)
    assert "15,652 of 16,476 unmasked mtDNA positions (94.99%)" in str(error)


def test_lineage_closest_refuses_before_the_table_and_logs(
    tmp_path, monkeypatch, caplog
) -> None:
    import logging

    from wgsextract_cli.commands._lineage import closest
    from wgsextract_cli.core import mitoleaf
    from wgsextract_cli.core import mt_heteroplasmy as mt

    def no_table(library):
        raise AssertionError("the table must not be resolved or downloaded")

    monkeypatch.setattr(mt, "load_evidence", lambda calls, raw: object())
    monkeypatch.setattr(
        closest,
        "sample_from_evidence",
        lambda evidence: sample(callable_positions=range(1, 1001)),
    )
    monkeypatch.setattr(mitoleaf, "ensure_table", no_table)
    with caplog.at_level(logging.WARNING):
        details, outputs = closest.rank([], mt.RCRS, tmp_path, 10, None)
    assert outputs == []
    assert details["records_compared"] == 0
    assert "matches" not in details
    assert "no published mitogenomes were compared" in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_download_plan_adds_mitoleaf_only_with_closest(tmp_path) -> None:
    from wgsextract_cli.api._specs.lineage import LineageMtParams
    from wgsextract_cli.core import mitoleaf
    from wgsextract_cli.server import analysis_downloads as plan

    without = LineageMtParams(input=tmp_path / "s.bam", tree_file=tmp_path / "t")
    with_closest = LineageMtParams(
        input=tmp_path / "s.bam", tree_file=tmp_path / "t", closest=10
    )
    assert plan.analysis_files(without) == []
    assert [url for url, _ in plan.analysis_files(with_closest)] == [mitoleaf.URL]
    assert plan.analysis_transfer_size(with_closest, [], {}) == mitoleaf.SIZE
    assert plan.analysis_licences(with_closest) == [mitoleaf.CREDIT]
    assert plan.analysis_licences(without) == []


@pytest.mark.parametrize(
    ("argv", "closest", "threads"),
    [
        ([], None, None),
        (["--closest"], 10, None),
        (["--closest", "3"], 3, None),
        (["--closest", "--threads", "2"], 10, 2),
    ],
)
def test_closest_bare_value_through_the_cli_parser(argv, closest, threads) -> None:
    from wgsextract_cli.cli import parser

    args = parser.build_parser()[0].parse_args(
        ["lineage", "mt", "--input", "s.bam", *argv]
    )
    assert (args.closest, args.threads) == (closest, threads)


@pytest.mark.parametrize("value", ["x"])
def test_closest_rejects_malformed_values(value) -> None:
    from wgsextract_cli.cli import parser

    with pytest.raises(SystemExit):
        parser.build_parser()[0].parse_args(
            ["lineage", "mt", "--input", "s.bam", "--closest", value]
        )


def test_existing_numeric_option_still_needs_a_value() -> None:
    from wgsextract_cli.cli import parser

    with pytest.raises(SystemExit):
        parser.build_parser()[0].parse_args(
            ["lineage", "mt", "--input", "s.bam", "--threads"]
        )
