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
    young = next(r for r in scored if r.haplogroup == "R-YOUNG")
    assert young.score == 0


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
