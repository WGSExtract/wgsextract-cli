"""Closest published mitogenome ranking on rebuilt, aligned haplotypes."""

import os
import random
from threading import Event
from unittest.mock import Mock

import psutil
import pytest

from tests.cli_helpers import parse_wgsextract
from wgsextract_cli.core.mt_closest import (
    MtClosestInsufficientEvidenceError,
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
    assert [(d.kind, d.sample, d.published) for d in differences][0] == (
        "substitution",
        "G",
        "A",
    )
    (run,) = differences[1:]
    assert (run.kind, len(run.sample), run.published) == ("insertion", 3, "-")
    assert 8001 <= run.position <= 8004


def test_mask_exclusion_on_both_sides() -> None:
    # 11778 and 9205-9206 are Marshall positions; 3107 is the placeholder.
    published = (*normalize_notation(["11778A"]), deletion(9205, 9206))
    assert compare_haplotypes((), published, COMPARED) == ()
    assert compare_haplotypes(published, (), COMPARED) == ()
    # An indel touching an excluded position under any placement is dropped.
    partly_masked = (deletion(9206, 9208),)
    assert compare_haplotypes((), partly_masked, COMPARED) == ()
    assert len(compare_haplotypes((), (deletion(9208, 9210),), COMPARED)) == 1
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
    ((kind, inserted),) = [
        (d.kind, len(d.sample)) for d in report.matches[2].differences
    ]
    assert (kind, inserted) == ("insertion", 2)
    assert rank_closest(query, published[2:3]).matches[0].distance == 3


def test_record_uncalled_positions_are_excluded_on_both_sides() -> None:
    published = MtPublishedMitogenome(
        "A1", "H1", normalize_notation(["73G"]), frozenset({16519})
    )
    report = rank_closest(sample("16519C"), [published])
    assert report.matches[0].distance == 1
    assert report.matches[0].compared_positions == len(COMPARED) - 1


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


def test_insertions_mutserve_does_not_look_for_are_not_differences() -> None:
    from wgsextract_cli.core.mt_closest import sample_from_evidence
    from wgsextract_cli.core.mt_heteroplasmy import Evidence, Reads

    covered = Reads("A", 100, 100, {}, {})
    built = sample_from_evidence(Evidence({}, dict.fromkeys(ALL_POSITIONS, covered)))
    report = rank_closest(
        built, [record("INSERTED", "315.1C"), record("DELETED", "5752del")]
    )
    assert [(m.accession, m.distance) for m in report.matches] == [
        ("INSERTED", 0),
        ("DELETED", 1),
    ]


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
    from wgsextract_cli.core.results import CommandResult, collecting

    result = CommandResult(command="lineage mt")
    with collecting(result):
        details, outputs = closest.rank([], mt.RCRS, tmp_path, 1, None)
    assert "Closest published mitogenomes" in result.text
    assert "B2" in result.text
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


def test_multi_base_insertion_dropped_at_its_excluded_anchor() -> None:
    insertion = normalize_notation(["309.1C", "309.2C"])
    assert compare_haplotypes(insertion, (), COMPARED - {309}) == ()
    assert compare_haplotypes((), insertion, COMPARED - {309}) == ()
    assert len(compare_haplotypes(insertion, (), COMPARED)) == 1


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
    "tree", [{"tree_file": "/data/tree.yaml"}, {"tree": "theytree"}]
)
def test_closest_allows_a_reviewed_download_with_any_tree_source(tree) -> None:
    from wgsextract_cli.server.analysis_downloads import can_review

    assert not can_review("lineage/mt", tree)
    assert can_review("lineage/mt", {**tree, "closest": 10})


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
    args, _ = parse_wgsextract("lineage", "mt", "--input", "s.bam", *argv)
    assert (args.closest, args.threads) == (closest, threads)


@pytest.mark.parametrize("value", ["x"])
def test_closest_rejects_malformed_values(value) -> None:
    with pytest.raises(SystemExit):
        parse_wgsextract("lineage", "mt", "--input", "s.bam", "--closest", value)


def test_existing_numeric_option_still_needs_a_value() -> None:
    with pytest.raises(SystemExit):
        parse_wgsextract("lineage", "mt", "--input", "s.bam", "--threads")


@pytest.mark.parametrize("sample_side", [True, False])
def test_excluded_evidence_never_changes_insertion_distance(sample_side: bool) -> None:
    # Reviewer's counterexamples: 4.1GG is anchored at callable position 4.
    def distance(events, compared):
        sides = (events, ()) if sample_side else ((), events)
        return len(compare_haplotypes(*sides, compared))

    insertion = normalize_notation(["4.1GG"])
    assert distance(insertion, COMPARED - {5, 6}) == 1
    with_excluded = normalize_notation(["4.1GG", "5G"])
    assert distance(insertion, COMPARED - {5}) == 1
    assert distance(with_excluded, COMPARED - {5}) == 1


def test_right_anchored_deletion_keeps_the_surviving_base_origin() -> None:
    from wgsextract_cli.core import mt_closest

    deletion_at_1 = [MtVariant(1, RCRS[:2], RCRS[1])]
    assert mt_closest._rebuild(RCRS, deletion_at_1)[:3] == RCRS[1:4]
    assert [mt_closest._origin(deletion_at_1, i) for i in range(3)] == [2, 3, 4]


def _brute_cost(a: str, b: str) -> int:
    """Full-matrix gap-affine DP with the WFA costs; no gap of one kind may
    directly follow a gap of the other kind."""
    from wgsextract_cli.core import mt_closest as m

    inf = 1 << 30
    n, k = len(a), len(b)
    match = [[inf] * (k + 1) for _ in range(n + 1)]
    gap_a = [[inf] * (k + 1) for _ in range(n + 1)]
    gap_b = [[inf] * (k + 1) for _ in range(n + 1)]
    match[0][0] = 0
    open_cost = m._WFA_GAP_OPEN + m._WFA_GAP_EXTEND
    for i in range(n + 1):
        for j in range(k + 1):
            if i and j:
                cost = 0 if a[i - 1] == b[j - 1] else m._WFA_MISMATCH
                match[i][j] = cost + min(
                    match[i - 1][j - 1], gap_a[i - 1][j - 1], gap_b[i - 1][j - 1]
                )
            if i:
                gap_a[i][j] = min(
                    match[i - 1][j] + open_cost, gap_a[i - 1][j] + m._WFA_GAP_EXTEND
                )
            if j:
                gap_b[i][j] = min(
                    match[i][j - 1] + open_cost, gap_b[i][j - 1] + m._WFA_GAP_EXTEND
                )
    return min(match[n][k], gap_a[n][k], gap_b[n][k])


def test_wfa_equals_brute_force_dp_on_short_random_sequences() -> None:
    from wgsextract_cli.core import mt_closest as m
    from wgsextract_cli.core.mt_closest import wfa_align

    rng = random.Random(2167)
    for _ in range(400):
        a = "".join(rng.choices("ACGT", k=rng.randrange(0, 25)))
        b = list(a)
        for _ in range(rng.randrange(0, 6)):
            at = rng.randrange(len(b) + 1)
            edit = rng.choice("sdi")
            if edit == "s" and at < len(b):
                b[at] = rng.choice("ACGT")
            elif edit == "d":
                del b[at : at + rng.choice((1, 2, 4))]
            else:
                b[at:at] = rng.choices("ACGT", k=rng.choice((1, 3)))
        b_text = "".join(b) if rng.random() < 0.8 else "".join(rng.choices("AC", k=9))
        cost, columns = wfa_align(a, b_text)
        assert cost == _brute_cost(a, b_text), (a, b_text)
        # The returned path itself realizes that cost, with no opposite gaps
        # touching, recomputed here independently of the aligner.
        path_cost, previous = 0, None
        for i, j in columns:
            kind = "a" if j is None else "b" if i is None else "m"
            if kind == "m":
                path_cost += 0 if a[i] == b_text[j] else 2
            else:
                assert {previous, kind} != {"a", "b"}, (a, b_text, columns)
                path_cost += 1 if previous == kind else 2
            previous = kind
        assert path_cost == cost, (a, b_text, columns)
        # One counted difference per mismatch column and per gap run.
        runs = sum(
            (i is None) != (j is None)
            and (
                k == 0
                or (columns[k - 1][0] is None) != (i is None)
                or None not in columns[k - 1]
            )
            for k, (i, j) in enumerate(columns)
        )
        mismatches = sum(
            i is not None and j is not None and a[i] != b_text[j] for i, j in columns
        )
        assert len(m._differences(a, b_text, (), (), columns)) == runs + mismatches
        assert [i for i, _ in columns if i is not None] == list(range(len(a)))
        assert [j for _, j in columns if j is not None] == list(range(len(b_text)))


@pytest.mark.parametrize("sample_side", [True, False])
def test_reviewer_window_counterexample_counts_four(sample_side: bool) -> None:
    changed = normalize_notation(["4G", "5C", "309A", "310C"])
    compared = COMPARED - set(range(6, 309))
    sides = (changed, ()) if sample_side else ((), changed)
    assert [d.position for d in compare_haplotypes(*sides, compared)] == [
        4,
        5,
        309,
        310,
    ]


@pytest.mark.parametrize("sample_side", [True, False])
def test_insertion_anchor_is_the_reference_column_before_it(sample_side: bool) -> None:
    # 4.1GG has the single anchor 4 (C before, A after).
    insertion = normalize_notation(["4.1GG"])
    sides = (insertion, ()) if sample_side else ((), insertion)
    assert compare_haplotypes(*sides, COMPARED - {4}) == ()
    (difference,) = compare_haplotypes(*sides, COMPARED - {5})
    assert difference.position == 4
    assert difference.kind == ("insertion" if sample_side else "deletion")


def test_events_at_excluded_positions_never_change_a_distance() -> None:
    rng = random.Random(21673)
    windows = (280, 490, 5720, 9180, 16160, 2000)
    exercised = set()
    for low in windows * 8:
        sites = rng.sample(range(low, low + 60), 8)
        excluded = frozenset(sites[:3])
        compared = COMPARED - excluded

        def events(positions, kind=None):
            tokens = []
            for p in positions:
                event = kind if kind is not None else rng.choice("sdi")
                if event == "s":
                    tokens.append(f"{p}{'G' if RCRS[p - 1] != 'G' else 'A'}")
                elif event == "d":
                    tokens.append(f"{p}del")
                else:
                    tokens.append(f"{p}.1{rng.choice('ACGT')}")
            try:
                return normalize_notation(tokens)
            except ValueError:
                return None

        base = [events(rng.sample(sites[3:], 2)) for _ in range(2)]
        extra = [events([p], kind) for p, kind in zip(sites[:3], "sdi", strict=True)]
        if None in base or None in extra:
            continue
        before = compare_haplotypes(base[0], base[1], compared)
        for kind, added in zip("sdi", extra, strict=True):
            try:
                after_sample = compare_haplotypes(
                    tuple(sorted({*base[0], *added})), base[1], compared
                )
                after_published = compare_haplotypes(
                    base[0], tuple(sorted({*base[1], *added})), compared
                )
            except ValueError:
                continue
            assert len(after_sample) == len(before)
            assert len(after_published) == len(before)
            exercised.add((low, kind))
    assert exercised == {(low, kind) for low in windows for kind in "sdi"}


def test_parallel_ranking_equals_serial_ranking() -> None:
    rng = random.Random(21674)
    sites = list(range(60, 16500, 37))

    def haplotype() -> tuple[MtVariant, ...]:
        tokens = set()
        for p in rng.sample(sites, rng.randrange(0, 5)):
            kind = rng.choice("ssssdi")
            if kind == "s":
                tokens.add(f"{p}{'G' if RCRS[p - 1] != 'G' else 'A'}")
            elif kind == "d":
                tokens.add(f"{p}del")
            else:
                tokens.add(f"{p}.1{rng.choice('ACGT')}")
        try:
            return normalize_notation(tokens)
        except ValueError:
            return ()

    base = haplotype()
    records = []
    for case in range(120):
        variants = tuple(
            sorted({v for v in base if rng.random() < 0.8} | set(haplotype()[:2]))
        )
        if _no_overlap(variants):
            records.append(MtPublishedMitogenome(f"R{case:03d}", "H", variants))
    # Uncalled masks that remove an event from the sample, from the record,
    # or from neither.
    extra = normalize_notation(["1000G"])
    records += [
        MtPublishedMitogenome(
            "M-sample", "H", base, frozenset({base[0].position} if base else ())
        ),
        MtPublishedMitogenome(
            "M-record", "H", tuple(sorted({*base, *extra})), frozenset({1000})
        ),
        MtPublishedMitogenome(
            "M-none", "H", tuple(sorted({*base, *extra})), frozenset({2})
        ),
    ]
    query = MtSampleHaplotype(base, ALL_POSITIONS)
    everything = len(records)
    serial = rank_closest(query, records, everything)
    assert len(serial.matches) == everything
    distances = {match.distance for match in serial.matches}
    assert 0 in distances and len(distances) > 1
    assert rank_closest(query, records, everything, workers=2) == serial
    assert rank_closest(query, list(reversed(records)), everything, workers=2) == serial


def _no_overlap(variants) -> bool:
    from wgsextract_cli.core import mt_closest as m

    try:
        m._check_events(variants)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("sample_side", [True, False])
def test_right_anchored_indels_use_their_true_anchor(sample_side: bool) -> None:
    def distance(events, compared):
        sides = (events, ()) if sample_side else ((), events)
        return len(compare_haplotypes(*sides, compared))

    # 3107.1A normalizes to 3108 T>AT: anchored at the excluded 3107.
    assert normalize_notation(["3107.1A"]) == (MtVariant(3108, "T", "AT"),)
    assert distance(normalize_notation(["3107.1A"]), COMPARED) == 0
    # 1del is right-anchored (1 GA>A): only position 1 is deleted.
    assert distance(normalize_notation(["1del"]), COMPARED - {2}) == 1
    assert distance(normalize_notation(["1del"]), COMPARED - {1}) == 0


@pytest.mark.parametrize("sample_side", [True, False])
def test_excluded_base_in_a_multi_base_allele_keeps_callable_ones(
    sample_side: bool,
) -> None:
    from wgsextract_cli.core.mt_variant_normalization import normalize_variant

    assert RCRS[3:5] == "CA"
    compared = COMPARED - {5}
    for allele in ("GA", "GG"):
        events = (normalize_variant(4, "CA", allele),)
        sides = (events, ()) if sample_side else ((), events)
        assert [d.position for d in compare_haplotypes(*sides, compared)] == [4]


@pytest.mark.parametrize("sample_side", [True, False])
def test_reported_insertion_reproduces_the_aligned_sequence(sample_side: bool) -> None:
    from wgsextract_cli.core import mt_closest as m

    events = normalize_notation(["4.1AG"])
    sides = (events, ()) if sample_side else ((), events)
    (difference,) = compare_haplotypes(*sides, COMPARED)
    bases = difference.sample if sample_side else difference.published
    p = difference.position
    assert RCRS[:p] + bases + RCRS[p:] == m._rebuild(RCRS, events)


@pytest.mark.parametrize("sample_side", [True, False])
def test_substitution_pair_next_to_excluded_positions_counts_two(
    sample_side: bool,
) -> None:
    # Earlier shortcut counterexample: 4G 5C with positions 3 and 6 excluded.
    events = normalize_notation(["4G", "5C"])
    sides = (events, ()) if sample_side else ((), events)
    assert len(compare_haplotypes(*sides, COMPARED - {3, 6})) == 2


@pytest.mark.parametrize("sample_side", [True, False])
def test_callable_insertion_before_the_first_base_counts(sample_side: bool) -> None:
    from wgsextract_cli.core.mt_variant_normalization import normalize_variant

    event = (normalize_variant(1, "G", "AG"),)
    assert event == (MtVariant(1, "G", "AG"),)
    sides = (event, ()) if sample_side else ((), event)
    (difference,) = compare_haplotypes(*sides, COMPARED)
    assert (difference.position, difference.index) == (0, 0)
    assert compare_haplotypes(*sides, COMPARED - {1}) == ()
    records = [MtPublishedMitogenome("A1", "H", () if sample_side else event)]
    query = MtSampleHaplotype(event if sample_side else (), ALL_POSITIONS)
    assert rank_closest(query, records).matches[0].distance == 1


def test_substitution_between_inserted_bases_keeps_its_insertion_index() -> None:
    from wgsextract_cli.commands._lineage.closest import _label

    (difference,) = compare_haplotypes(
        normalize_notation(["4.1AG"]), normalize_notation(["4.1AT"]), COMPARED
    )
    assert (difference.position, difference.index) == (4, 2)
    assert (difference.kind, difference.sample, difference.published) == (
        "substitution",
        "G",
        "T",
    )
    assert _label(difference) == "4.2:G/T"


def _apply_gap(sequence: str, events, difference) -> str:
    """Insert a reported gap run's bases into the side that lacks them."""
    from wgsextract_cli.core import mt_closest as m

    target = (difference.position, difference.index)
    bases = (
        difference.sample if difference.kind == "insertion" else difference.published
    )
    if target == (0, 0):
        return bases + sequence
    (after,) = [i for i in range(len(sequence)) if m._origin_index(events, i) == target]
    return sequence[: after + 1] + bases + sequence[after + 1 :]


@pytest.mark.parametrize("sample_side", [True, False])
@pytest.mark.parametrize("changed", ["4.1AGT", "4.1GAT"])
def test_gap_label_is_unambiguous_next_to_inserted_bases(
    changed: str, sample_side: bool
) -> None:
    from wgsextract_cli.core import mt_closest as m

    shared = normalize_notation(["4.1GT"])
    other = normalize_notation([changed])
    sides = (other, shared) if sample_side else (shared, other)
    (difference,) = compare_haplotypes(*sides, COMPARED)
    lacking = shared
    assert _apply_gap(m._rebuild(RCRS, lacking), lacking, difference) == m._rebuild(
        RCRS, other
    )
    labels = {
        (d.position, d.index)
        for c in ("4.1AGT", "4.1GAT")
        for d in compare_haplotypes(normalize_notation([c]), shared, COMPARED)
    }
    assert len(labels) == 2


def test_pool_size_respects_budget_groups_and_windows_limit() -> None:
    from wgsextract_cli.core.mt_closest import pool_size

    assert pool_size(64, 10_000, "win32") == 61
    assert pool_size(64, 10_000, "linux") == 64
    assert pool_size(8, 10_000, "win32") == 8
    assert pool_size(8, 3, "win32") == 3
    assert pool_size(0, 5, "linux") == 1


def _worker_children() -> list:
    """Live child processes of this test, except multiprocessing's resource
    tracker, which lives as long as the parent by design."""
    workers = []
    for child in psutil.Process().children(recursive=True):
        try:
            if (
                not child.is_running()
                or child.status() == psutil.STATUS_ZOMBIE
                or "resource_tracker" in " ".join(child.cmdline())
            ):
                continue
        except psutil.NoSuchProcess:
            # Includes ZombieProcess: a child can exit between inspection calls.
            continue
        except psutil.AccessDenied:
            # An unreadable child is not evidence that the worker is gone.
            pass
        workers.append(child)
    return workers


@pytest.mark.parametrize("method", ["is_running", "status", "cmdline"])
@pytest.mark.parametrize("error_type", [psutil.NoSuchProcess, psutil.ZombieProcess])
def test_2910_worker_children_ignores_child_that_exits_during_inspection(
    monkeypatch, method, error_type
) -> None:
    exited = Mock(spec=psutil.Process)
    exited.is_running.return_value = True
    exited.status.return_value = psutil.STATUS_RUNNING
    getattr(exited, method).side_effect = error_type(pid=123)
    live = Mock(spec=psutil.Process)
    live.is_running.return_value = True
    live.status.return_value = psutil.STATUS_RUNNING
    live.cmdline.return_value = ["python", "worker.py"]
    monkeypatch.setattr(
        psutil.Process, "children", lambda self, recursive: [exited, live]
    )

    assert _worker_children() == [live]


@pytest.mark.parametrize("method", ["is_running", "status", "cmdline"])
def test_worker_children_keeps_child_with_access_denied(monkeypatch, method) -> None:
    child = Mock(spec=psutil.Process)
    child.is_running.return_value = True
    child.status.return_value = psutil.STATUS_RUNNING
    getattr(child, method).side_effect = psutil.AccessDenied(pid=123)
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive: [child])

    assert _worker_children() == [child]


@pytest.mark.parametrize(
    ("running", "status", "cmdline", "is_worker"),
    [
        (False, psutil.STATUS_RUNNING, ["python", "worker.py"], False),
        (True, psutil.STATUS_ZOMBIE, ["python", "worker.py"], False),
        (True, psutil.STATUS_RUNNING, ["python", "resource_tracker"], False),
        (True, psutil.STATUS_RUNNING, ["python", "worker.py"], True),
    ],
)
def test_worker_children_filters_only_gone_children_and_resource_tracker(
    monkeypatch, running, status, cmdline, is_worker
) -> None:
    child = Mock(spec=psutil.Process)
    child.is_running.return_value = running
    child.status.return_value = status
    child.cmdline.return_value = cmdline
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive: [child])

    assert _worker_children() == ([child] if is_worker else [])


def _exit_abruptly() -> None:
    """End this process at once, skipping cleanup and exception handling."""
    os._exit(1)


class _ExitOnUnpickle:
    """Unpickling this in a worker ends that process abruptly.

    It names a module-level function, not os._exit itself: coverage's
    ``patch = _exit`` replaces os._exit with a local function that pickle
    can't name (#796)."""

    def __reduce__(self):
        return (_exit_abruptly, ())


def test_exit_on_unpickle_pickles_while_os_exit_is_patched(monkeypatch) -> None:
    import pickle

    def coverage_os_exit_patch(status: int) -> None:  # as coverage's patch
        raise AssertionError("not called while pickling")

    monkeypatch.setattr(os, "_exit", coverage_os_exit_patch)
    poison = ((), (MtVariant(1000, "T", _ExitOnUnpickle()),))  # type: ignore[arg-type]
    assert b"_exit_abruptly" in pickle.dumps(poison)


def _slow_keys(count: int) -> list:
    """Groups that take a noticeable time each: many scattered differences."""
    rng = random.Random(2167)
    keys = []
    for _ in range(count):
        tokens = {
            f"{p}{'G' if RCRS[p - 1] != 'G' else 'A'}"
            for p in rng.sample(range(100, 16400, 7), 60)
            if p not in (3107,)
        }
        keys.append(((), normalize_notation(tokens)))
    return keys


def _within(seconds: float, function, *args):
    """Run ``function`` and fail instead of hanging past ``seconds``."""
    import threading

    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["value"] = function(*args)
        except BaseException as error:  # re-raised in the test thread
            outcome["error"] = error

    # A daemon thread, so a hang fails this test instead of blocking exit.
    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    runner.join(seconds)
    assert not runner.is_alive(), f"still running after {seconds} s"
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome.get("value")


def test_cancelled_pool_stops_and_leaves_no_workers(monkeypatch) -> None:
    from wgsextract_cli.core import mt_closest as m

    calls = {"n": 0}

    def cancel_on_third() -> None:
        calls["n"] += 1
        if calls["n"] >= 3:
            raise KeyboardInterrupt

    keys = _slow_keys(64)
    monkeypatch.setattr(m, "checkpoint", cancel_on_third)
    with pytest.raises(KeyboardInterrupt):
        m._align_groups(keys, 2)
    assert _worker_children() == []
    # The serial path checks before each group too.
    calls["n"] = 2
    with pytest.raises(KeyboardInterrupt):
        m._align_groups(keys, 1)
    assert calls["n"] == 3


def test_worker_that_exits_abruptly_fails_promptly() -> None:
    from wgsextract_cli.core import mt_closest as m
    from wgsextract_cli.core.utils import WGSExtractError

    poison = ((), (MtVariant(1000, "T", _ExitOnUnpickle()),))  # type: ignore[arg-type]
    keys = _slow_keys(8) + [poison] + _slow_keys(8)
    with pytest.raises(WGSExtractError, match="ended unexpectedly"):
        _within(60, m._align_groups, keys, 2)
    assert _worker_children() == []


def test_worker_exit_during_shutdown_keeps_unexpected_exit_error(monkeypatch) -> None:
    from concurrent.futures import Future
    from concurrent.futures.process import BrokenProcessPool

    from wgsextract_cli.core import mt_closest as m
    from wgsextract_cli.core.utils import WGSExtractError

    class ExitingWorker:
        pid = 12345
        alive = True
        joined = False

        def is_alive(self):
            alive = self.alive
            # The executor's manager ends the worker just after this check.
            self.alive = False
            return alive

        def terminate(self):
            # multiprocessing tolerates an already-exited Windows process.
            self.alive = False

        def join(self, timeout):
            assert not self.alive
            self.joined = True

    worker = ExitingWorker()
    shutdowns = []

    class BrokenExecutor:
        def __init__(self, **kwargs):
            self._processes = {worker.pid: worker}

        def submit(self, function, batch):
            future = Future()
            future.set_exception(BrokenProcessPool("worker exited"))
            return future

        def shutdown(self, *, wait, cancel_futures):
            shutdowns.append((wait, cancel_futures))
            self._processes = None

    def windows_kill(pid, sig):
        assert pid == worker.pid
        assert not worker.alive
        raise PermissionError(5, "Access is denied: worker already exited")

    monkeypatch.setattr(m, "ProcessPoolExecutor", BrokenExecutor)
    monkeypatch.setattr(os, "kill", windows_kill)
    with pytest.raises(WGSExtractError, match="ended unexpectedly") as error:
        rank_closest(sample("73G"), [record("A"), record("B", "263G")], workers=2)
    assert isinstance(error.value.__cause__, BrokenProcessPool)
    assert worker.joined
    assert shutdowns == [(False, True)]


def _worker_test_allele(started, broken: bool) -> str | None:
    if broken:
        assert started.wait(timeout=30), "the second worker never started"
        return None
    started.set()
    Event().wait(timeout=30)
    return "A"


class _WorkerTestAllele:
    def __init__(self, started, *, broken: bool) -> None:
        self.started = started
        self.broken = broken

    def __reduce__(self):
        return _worker_test_allele, (self.started, self.broken)


def test_worker_error_surfaces_before_other_chunks_finish() -> None:
    import multiprocessing

    from wgsextract_cli.core import mt_closest as m

    with multiprocessing.get_context("spawn").Manager() as manager:
        started = manager.Event()
        failing_alt = _WorkerTestAllele(started, broken=True)
        blocked_alt = _WorkerTestAllele(started, broken=False)
        broken = ((), (MtVariant(1000, "T", failing_alt),))  # type: ignore[arg-type]
        blocked = ((), (MtVariant(1000, "T", blocked_alt),))  # type: ignore[arg-type]
        # The first chunk raises TypeError only after a second worker starts.
        with pytest.raises(TypeError):
            _within(10, m._align_groups, [broken] * 16 + [blocked] * (16 * 12), 2)
    assert _worker_children() == []


def test_false_prune_counterexamples_keep_both_ties() -> None:
    # Review 3: a shared deletion, or shared substitutions forming a repeat,
    # once made a lower bound overcount; both A and B are distance 1.
    b_bases = RCRS[4:22] + RCRS[73:310]
    query = sample("23-73del")
    records = [
        record("A", "23-73del", "5G"),
        record("B", "23-73del", f"4.1{b_bases}", "310.1G"),
    ]
    report = rank_closest(query, records, 1)
    assert [(m.accession, m.distance) for m in report.matches] == [("A", 1), ("B", 1)]
    word = RCRS[4:21] + "A" * 16 + RCRS[292:310]
    periodic = word * 6
    shared = [
        f"{p}{periodic[p - 5]}" for p in range(5, 311) if periodic[p - 5] != RCRS[p - 1]
    ]
    query = sample(*shared)
    records = [
        record("A", *shared, "5G" if "5" not in {t[:-1] for t in shared} else "4G"),
        record("B", *shared, f"4.1{word}", "310.1G"),
    ]
    report = rank_closest(query, records, 1)
    assert [(m.accession, m.distance) for m in report.matches] == [("A", 1), ("B", 1)]
