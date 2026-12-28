# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the native Python callYsnps Y-DNA haplogroup scorer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.ydna.callysnps import (
    ScoringConfig,
    SnpCall,
    load_tmrca_table,
    prediction,
    score_haplogroups,
    top_scoring_haplogroups,
)
from wgsextract_cli.ydna.yleaf_native.analysis import analyze
from wgsextract_cli.ydna.yleaf_native.markers import Call, Marker
from wgsextract_cli.ydna.yleaf_native.tree import Tree


def _write_mini_tree(tmp_path: Path) -> Tree:
    tree_path = tmp_path / "tree.json"
    tree_path.write_text(
        json.dumps(
            {
                Tree.ROOT_KEY: ["R"],
                "R": ["R-M269"],
                "R-M269": ["R-L23"],
                "R-L23": ["R-L51"],
                "R-L51": ["R-L52"],
                "R-L52": ["R-L151"],
                "R-L151": ["R-P312"],
                "R-P312": ["R-L21"],
                "R-L21": ["R-DF13"],
                "R-DF13": ["R-MODERN"],
                "R-MODERN": [],
            }
        ),
        encoding="utf-8",
    )
    return Tree(tree_path)


def test_tmrca_gap_penalty_rejects_spurious_adna_jump() -> None:
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("R-M269", "R>R-M269", "+", "C", "A", "C", 0, 4),
        SnpCall("R-L23", "R>R-M269>R-L23", "+", "G", "T", "G", 0, 3),
        # Single C>T deamination read jumping 6 nodes and 5,900 TMRCA years
        SnpCall(
            "R-MODERN",
            "R>R-M269>R-L23>R-L51>R-L52>R-L151>R-P312>R-L21>R-DF13>R-MODERN",
            "+",
            "T",
            "C",
            "T",
            0,
            1,
        ),
    ]
    tmrca = {
        "R": 28000,
        "R-M269": 6400,
        "R-L23": 6100,
        "R-MODERN": 200,
    }
    scored = score_haplogroups(calls, tmrca=tmrca)
    top = top_scoring_haplogroups(scored, top=3)
    assert top[0].haplogroup == "R-L23"
    assert top[0].score == 3
    modern = next(r for r in scored if r.haplogroup == "R-MODERN")
    assert modern.potential_adna_damage is True
    assert modern.score < top[0].score


def test_sample_age_filters_clades_formed_after_sample() -> None:
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("R-M269", "R>R-M269", "+", "C", "A", "C", 0, 5),
        SnpCall("R-L51", "R>R-M269>R-L51", "+", "G", "T", "G", 0, 5),
        SnpCall("R-YOUNG", "R>R-M269>R-L51>R-YOUNG", "+", "G", "A", "G", 0, 5),
    ]
    tmrca = {"R": 28000, "R-M269": 6400, "R-L51": 5700, "R-YOUNG": 1500}
    # Parent of R-YOUNG is R-L51 (TMRCA 5700 -> formed date 5700); sample_age 6000 > 5700
    scored = score_haplogroups(
        calls, tmrca=tmrca, config=ScoringConfig(sample_age=6000)
    )
    top = top_scoring_haplogroups(scored, top=3)
    assert top[0].haplogroup == "R-L51"
    assert all(r.haplogroup != "R-YOUNG" for r in top)
    assert all(r.haplogroup != "R-YOUNG" or r.score == 0 for r in scored)


def test_terminal_split_not_penalized() -> None:
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("R-M269", "R>R-M269", "+", "C", "A", "C", 0, 5),
        SnpCall("R-M269", "R>R-M269", "-", "G", "G", "T", 5, 0),
        SnpCall("R-M269", "R>R-M269", "-", "A", "A", "C", 5, 0),
    ]
    scored = score_haplogroups(calls)
    top = top_scoring_haplogroups(scored, top=2)
    assert top[0].haplogroup == "R-M269"
    assert top[0].score == 2


def test_adapter_works_with_and_without_tmrca(tmp_path: Path) -> None:
    tree = _write_mini_tree(tmp_path)
    markers = [
        Marker("chrY", "M207", "R", 100, "G->A", "G", "A"),
        Marker("chrY", "M269", "R-M269", 200, "A->C", "A", "C"),
        Marker("chrY", "L23", "R-L23", 300, "T->G", "T", "G"),
    ]
    calls = {
        100: Call("A", 3, 100.0),
        200: Call("C", 2, 100.0),
        300: Call("G", 1, 100.0),
    }
    res_no_tmrca = prediction(tree, markers, calls, tmrca=None, min_reads=1)
    assert res_no_tmrca["status"] == "called"
    assert res_no_tmrca["haplogroup"] == "R-L23"
    assert res_no_tmrca["score"] == 3
    assert res_no_tmrca["tmrca_available"] is False

    res_tmrca = prediction(
        tree,
        markers,
        calls,
        tmrca={"R": 28000, "R-M269": 6400, "R-L23": 6100},
        tmrca_source="test",
        min_reads=1,
    )
    assert res_tmrca["haplogroup"] == "R-L23"
    assert res_tmrca["tmrca_available"] is True
    assert res_tmrca["tmrca_source"] == "test"


def test_bundled_yfull_tmrca_loads() -> None:
    table, source = load_tmrca_table(tree_id="yfull")
    assert source == "bundled:yfull_tmrca.tsv.gz"
    assert len(table) > 40000
    assert table["R-M269"] > 5000
    empty, none_src = load_tmrca_table(tree_id="isogg")
    assert empty == {}
    assert none_src is None


def test_sample_age_requires_callysnps_engine(tmp_path: Path) -> None:
    dummy = tmp_path / "sample.bam"
    dummy.write_bytes(b"")
    with pytest.raises(WGSExtractError, match="--engine callysnps"):
        analyze(
            dummy,
            tmp_path / "out",
            build="hg38",
            engine="yleaf",
            sample_age=4500,
        )


def test_callysnps_rejects_ancient_flag(tmp_path: Path) -> None:
    dummy = tmp_path / "sample.bam"
    dummy.write_bytes(b"")
    with pytest.raises(WGSExtractError, match="--ancient"):
        analyze(
            dummy,
            tmp_path / "out",
            build="hg38",
            engine="callysnps",
            ancient=True,
        )


def test_adapter_skips_rejected_calls_and_uses_exact_allele_depths(
    tmp_path: Path,
) -> None:
    tree = _write_mini_tree(tmp_path)
    markers = [
        Marker("chrY", "M207", "R", 100, "G->A", "G", "A"),
        Marker("chrY", "M269", "R-M269", 200, "A->C", "A", "C"),
        Marker("chrY", "L23", "R-L23", 300, "T->G", "T", "G"),
    ]
    calls = {
        # VCF AD=1,2 (1 ancestral G, 2 derived A -> derived_reads=2, total=3 -> "+")
        100: Call("A", 2, 66.7, allele_depths={"G": 1, "A": 2}),
        # Rejected VCF call with positive depth must be ignored
        200: Call("A", 5, 100.0, description="Failed FILTER"),
        # Third allele outside {T, G} without allele_depths must be ignored
        300: Call("C", 4, 100.0),
    }
    res = prediction(tree, markers, calls, min_reads=1)
    assert res["status"] == "called"
    assert res["haplogroup"] == "R"
    assert res["scored_snp_count"] == 1


def test_age_ineligible_clades_excluded_from_results() -> None:
    calls = [
        SnpCall("R-YOUNG", "R>R-L51>R-YOUNG", "+", "G", "A", "G", 0, 5),
    ]
    tmrca = {"R": 28000, "R-L51": 5700, "R-YOUNG": 1500}
    scored = score_haplogroups(
        calls, tmrca=tmrca, config=ScoringConfig(sample_age=6000)
    )
    assert top_scoring_haplogroups(scored, top=5) == []


def test_exact_component_matching_and_multi_level_tie_breaking() -> None:
    # 1. Suffix collision IJ>J>J1 must not match J inside IJ
    # 2. Sibling substring collision R-L2 vs R-L21 must keep R-L2 terminal
    # 3. Multi-level tie R>A>A1>A2 vs R>D>D1>D2 must promote R (not A)
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("A", "R>A", "+", "C", "A", "C", 0, 5),
        SnpCall("A1", "R>A>A1", "+", "G", "T", "G", 0, 5),
        SnpCall("A2", "R>A>A1>A2", "+", "T", "A", "T", 0, 5),
        SnpCall("D", "R>D", "+", "C", "A", "C", 0, 5),
        SnpCall("D1", "R>D>D1", "+", "G", "T", "G", 0, 5),
        SnpCall("D2", "R>D>D1>D2", "+", "T", "A", "T", 0, 5),
    ]
    scored = score_haplogroups(calls)
    top = top_scoring_haplogroups(scored, top=1)
    assert top[0].haplogroup == "R"

    # Partial TMRCA table: missing terminal age must not create a false gap penalty
    partial_calls = [
        SnpCall("IJ", "IJ", "+", "A", "G", "A", 0, 5),
        SnpCall("J", "IJ>J", "+", "C", "A", "C", 0, 5),
        SnpCall("J1", "IJ>J>J1a>J1b>J1c>J1d>J1", "+", "T", "C", "T", 0, 1),
    ]
    scored_partial = score_haplogroups(partial_calls, tmrca={"IJ": 40000, "J": 10000})
    j1 = next(r for r in scored_partial if r.haplogroup == "J1")
    assert j1.short_path == "J>J1a>J1b>J1c>J1d>J1"
    assert j1.score == 3  # no false gap penalty when J1 is absent from partial table

    # Sibling substring collision: R-L2 followed by single-SNP R-L21 at END
    sibling_calls = [
        SnpCall("R-L2", "R>R-L2", "+", "C", "A", "C", 0, 5),
        SnpCall("R-L2", "R>R-L2", "-", "G", "G", "T", 5, 0),
        SnpCall("R-L21", "R>R-L21", "+", "A", "G", "A", 0, 5),
    ]
    scored_sib = score_haplogroups(sibling_calls)
    l2 = next(r for r in scored_sib if r.haplogroup == "R-L2")
    assert l2.score == 1  # terminal split: ancestral SNP at R-L2 not subtracted


def test_component_sort_keeps_subtrees_contiguous_and_age_excluded_child_keeps_parent_terminal() -> (
    None
):
    # R>R-L2>R-CHILD must stay contiguous after R>R-L2 even when R>R-L21 exists
    calls = [
        SnpCall("R-L2", "R>R-L2", "+", "C", "A", "C", 0, 5),
        SnpCall("R-L21", "R>R-L21", "+", "A", "G", "A", 0, 5),
        SnpCall("R-CHILD", "R>R-L2>R-CHILD", "+", "T", "G", "T", 0, 5),
    ]
    scored = score_haplogroups(calls)
    top = top_scoring_haplogroups(scored, top=1)
    assert top[0].haplogroup == "R-CHILD"
    assert top[0].score == 2

    # Age-ineligible child must leave eligible parent terminal (no ancestral penalty)
    age_calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("R-L51", "R>R-L51", "+", "C", "A", "C", 0, 5),
        SnpCall("R-L51", "R>R-L51", "-", "G", "G", "T", 5, 0),
        SnpCall("R-YOUNG", "R>R-L51>R-YOUNG", "+", "T", "A", "T", 0, 5),
    ]
    tmrca = {"R": 28000, "R-L51": 5700, "R-YOUNG": 1500}
    scored_age = score_haplogroups(
        age_calls, tmrca=tmrca, config=ScoringConfig(sample_age=6000)
    )
    l51 = next(r for r in scored_age if r.haplogroup == "R-L51")
    assert l51.score == 2  # parent stayed terminal, ancestral SNP not subtracted


def test_vcf_call_preserves_allele_depths_and_rejects_off_pair_base(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.ydna.yleaf_native.vcf_calls import _call as vcf_record_call

    tree = _write_mini_tree(tmp_path)
    markers = [
        Marker("chrY", "M207", "R", 100, "G->A", "G", "A"),
        Marker("chrY", "M269", "R-M269", 200, "A->C", "A", "C"),
    ]
    # VCF AD=1,2 (REF=G=1, ALT=A=2, GT=1) -> derived A with total=3
    vcf_c = vcf_record_call(
        ["chrY", "100", ".", "G", "A", "40", "PASS", ".", "GT:AD:DP", "1:1,2:3"],
        block=False,
        quality=20,
    )
    assert vcf_c.allele_depths == {"G": 1, "A": 2}
    # Off-pair majority base G (A=0, C=1, G=99) must be skipped, not counted as 100% C
    off_pair = Call("G", 100, 99.0, allele_depths={"A": 0, "C": 1, "G": 99})
    res = prediction(tree, markers, {100: vcf_c, 200: off_pair}, min_reads=1)
    assert res["status"] == "called"
    assert res["haplogroup"] == "R"
    assert res["scored_snp_count"] == 1

    # gVCF reference block must not leak block-start AD counts to interior bases
    block_call = vcf_record_call(
        [
            "chrY",
            "100",
            ".",
            "A",
            "<NON_REF>",
            "40",
            "PASS",
            "END=250",
            "GT:AD:MIN_DP",
            "0:10,0:10",
        ],
        block=True,
        quality=20,
    )
    assert block_call.allele_depths is None


def test_unknown_only_nodes_do_not_blacklist_descendants() -> None:
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("A", "R>A", "?", "C", "A", "C", 1, 1),
        SnpCall("B", "R>A>B", "?", "G", "T", "G", 1, 1),
        SnpCall("C", "R>A>B>C", "+", "T", "A", "T", 0, 5),
    ]
    scored = score_haplogroups(calls)
    top = top_scoring_haplogroups(scored, top=1)
    assert top[0].haplogroup == "C"
    assert top[0].score == 2


def test_age_excluded_branch_does_not_blacklist_eligible_sibling() -> None:
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("R-L51", "R>R-L51", "+", "C", "A", "C", 0, 5),
        # Age-excluded child under R-A (TMRCA 5000 < sample_age 6000)
        SnpCall("R-YOUNG", "R>R-L51>R-A>R-YOUNG", "+", "G", "T", "G", 0, 5),
        # Eligible sibling under R-L51 (TMRCA 8000 >= sample_age 6000)
        SnpCall("R-Z", "R>R-L51>R-Z", "+", "T", "A", "T", 0, 5),
    ]
    tmrca = {"R": 28000, "R-L51": 8000, "R-A": 5000, "R-YOUNG": 1500, "R-Z": 6500}
    scored = score_haplogroups(
        calls, tmrca=tmrca, config=ScoringConfig(sample_age=6000)
    )
    top = top_scoring_haplogroups(scored, top=1)
    assert top[0].haplogroup == "R-Z"
    assert top[0].score == 3


def test_adapter_enforces_dp_capped_reads_threshold(tmp_path: Path) -> None:
    from wgsextract_cli.ydna.yleaf_native.vcf_calls import _call as vcf_record_call

    tree = _write_mini_tree(tmp_path)
    markers = [
        Marker("chrY", "M207", "R", 100, "G->A", "G", "A"),
        Marker("chrY", "M269", "R-M269", 200, "A->C", "A", "C"),
    ]
    # DP=0 with AD=0,1 must be rejected even at min_reads=1
    dp0 = vcf_record_call(
        ["chrY", "100", ".", "G", "A", "40", "PASS", ".", "GT:AD:DP", "1:0,1:0"],
        block=False,
        quality=20,
    )
    # DP=1 with AD=0,10 must be rejected at min_reads=5
    dp1 = vcf_record_call(
        ["chrY", "200", ".", "A", "C", "40", "PASS", ".", "GT:AD:DP", "1:0,10:1"],
        block=False,
        quality=20,
    )
    # DP=6 with AD=2,4 has total depth 6 >= 5 (even though winning allele is 4) -> accepted
    dp6 = vcf_record_call(
        ["chrY", "100", ".", "G", "A", "40", "PASS", ".", "GT:AD:DP", "1:2,4:6"],
        block=False,
        quality=20,
    )
    assert (
        prediction(tree, markers, {100: dp0}, min_reads=1)["status"]
        == "no_positive_evidence"
    )
    assert (
        prediction(tree, markers, {200: dp1}, min_reads=5)["status"]
        == "no_positive_evidence"
    )
    assert prediction(tree, markers, {100: dp6}, min_reads=5)["haplogroup"] == "R"


def test_callysnps_rejects_cfasta(tmp_path: Path) -> None:
    dummy = tmp_path / "sample.cfasta.fa.gz"
    dummy.write_bytes(b"")
    with pytest.raises(WGSExtractError, match="cFASTA"):
        analyze(dummy, tmp_path / "out", build="hg38", engine="callysnps")


def test_age_exclusion_propagates_across_undated_intermediate() -> None:
    # A has TMRCA 5000 < sample_age 6000, B is missing from tmrca -> C must also be excluded
    calls = [
        SnpCall("R", "R", "+", "A", "G", "A", 0, 5),
        SnpCall("C", "R>A>B>C", "+", "T", "A", "T", 0, 5),
    ]
    scored = score_haplogroups(
        calls,
        tmrca={"R": 28000, "A": 5000},
        config=ScoringConfig(sample_age=6000),
    )
    top = top_scoring_haplogroups(scored, top=2)
    assert [r.haplogroup for r in top] == ["R"]


def test_canonical_single_parent_paths_ignore_duplicate_overlay(tmp_path: Path) -> None:
    # FTDNA-style overlay where J appears under both CF (overlay) and IJ (native)
    tree_path = tmp_path / "ftdna.json"
    tree_path.write_text(
        json.dumps(
            {
                Tree.ROOT_KEY: ["CF", "CF-P143"],
                "CF": ["J"],
                "CF-P143": ["IJ"],
                "IJ": ["J"],
                "J": [],
            }
        ),
        encoding="utf-8",
    )
    tree = Tree(tree_path)
    markers = [
        Marker("chrY", "P143", "CF-P143", 100, "G->A", "G", "A"),
        Marker("chrY", "M429", "IJ", 200, "A->C", "A", "C"),
        Marker("chrY", "M304", "J", 300, "T->G", "T", "G"),
    ]
    calls = {
        100: Call("A", 5, 100.0),
        200: Call("C", 5, 100.0),
        300: Call("G", 5, 100.0),
    }
    res = prediction(tree, markers, calls, min_reads=1)
    assert res["haplogroup"] == "J"
    assert res["score"] == 3
