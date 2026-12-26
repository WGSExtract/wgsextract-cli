"""Independent Clade Finder-style rules on matched native tree evidence."""

import json

import pytest
from jsonschema import Draft202012Validator

from tests.htslib_helpers import needs_htslib
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli.core.results import CommandResult, collecting, load_schema
from wgsextract_cli.ydna.clade_finder import prediction, rank
from wgsextract_cli.ydna.yleaf_native import analysis
from wgsextract_cli.ydna.yleaf_native.predict import HgMarkersLinker
from wgsextract_cli.ydna.yleaf_native.tree import Tree


@pytest.fixture
def small_tree(tmp_path):
    path = tmp_path / "tree.json"
    path.write_text(
        json.dumps(
            {Tree.ROOT_KEY: ["R", "C"], "R": ["R1", "R2"], "R1": [], "R2": [], "C": []}
        )
    )
    return Tree(path)


def evidence(counts):
    result = {}
    for name, (positives, negatives) in counts.items():
        calls = HgMarkersLinker()
        for index in range(positives):
            calls.add(f"{name}-positive-{index}", "D")
        for index in range(negatives):
            calls.add(f"{name}-negative-{index}", "A")
        result[name] = calls
    return result


def test_clear_terminal_clade(small_tree):
    candidates = rank(small_tree, evidence({"R": (1, 0), "R1": (2, 0), "C": (0, 1)}))
    assert [(item.haplogroup, item.score) for item in candidates] == [("R1", 3)]
    assert [
        (branch.haplogroup, branch.positives, branch.negatives)
        for branch in candidates[0].path
    ] == [(Tree.ROOT_KEY, 0, 0), ("R", 1, 0), ("R1", 2, 0)]
    assert candidates[0].stop_reason == "no_children_in_tree"


def test_conflicting_ancestor_negatives_change_winner(small_tree):
    calls = evidence({"R": (0, 2), "R1": (3, 0), "C": (2, 0)})
    assert [(item.haplogroup, item.score) for item in rank(small_tree, calls)] == [
        ("C", 2)
    ]


def test_terminal_negative_reduces_score_and_is_reported(small_tree):
    candidates = rank(small_tree, evidence({"R1": (3, 1)}))
    assert candidates[0].score == 2
    assert candidates[0].conflicts == ["R1"]
    assert candidates[0].path[-1].negatives == 1


def test_ancestor_with_most_markers_does_not_outrank_deeper_clade(small_tree):
    # As in real data: hundreds of known SNPs at an old branch, one at the tip.
    candidates = rank(small_tree, evidence({"R": (400, 20), "R1": (1, 0)}))
    assert [(item.haplogroup, item.score) for item in candidates] == [("R1", 381)]


def test_path_follows_every_parent_a_tree_lists(tmp_path):
    # The FTDNA tree's shape: J under its real parent and an empty backbone copy.
    path = tmp_path / "tree.json"
    path.write_text(
        json.dumps(
            {
                Tree.ROOT_KEY: ["CF-P143", "CF"],
                "CF-P143": ["IJ"],
                "IJ": ["J"],
                "CF": ["J"],
                "J": [],
            }
        )
    )
    calls = evidence({"CF-P143": (30, 1), "IJ": (4, 0), "J": (2, 0)})
    (candidate,) = rank(Tree(path), calls)
    assert (candidate.haplogroup, candidate.score) == ("J", 35)
    assert [item.haplogroup for item in candidate.path] == [
        Tree.ROOT_KEY,
        "CF",
        "CF-P143",
        "IJ",
        "J",
    ]


def test_missing_calls_do_not_extend_to_untested_clades(small_tree):
    candidates = rank(small_tree, evidence({"R": (1, 0)}))
    assert [(item.haplogroup, item.score) for item in candidates] == [("R", 1)]
    assert candidates[0].stop_reason == "no_tested_children"
    assert [
        (child.positives, child.negatives) for child in candidates[0].child_evidence
    ] == [(0, 0), (0, 0)]


def test_ties_keep_all_maxima_without_single_winner(small_tree):
    result = prediction(small_tree, evidence({"R1": (1, 0), "R2": (1, 0)}))
    assert result["status"] == "tie"
    assert result["haplogroup"] == "NA"
    assert result["score"] == 1
    assert [item["haplogroup"] for item in result["candidates"]] == ["R1", "R2"]
    assert result["common_ancestor"] == "R"
    assert result["candidates"][0]["off_path_positives"] == ["R2"]


@pytest.mark.parametrize("counts", [{}, {"R": (0, 2)}])
def test_no_positive_evidence_has_no_candidate(small_tree, counts):
    assert prediction(small_tree, evidence(counts)) == {
        "haplogroup": "NA",
        "status": "no_positive_evidence",
        "score": None,
        "common_ancestor": None,
        "candidates": [],
    }


def test_evenly_contradicted_child_ties_with_its_parent(small_tree):
    result = prediction(small_tree, evidence({"R": (3, 0), "R1": (1, 1)}))
    assert result["status"] == "tie"
    assert [item["haplogroup"] for item in result["candidates"]] == ["R", "R1"]
    assert result["common_ancestor"] == "R"


def test_negative_score_is_not_a_qc_threshold(small_tree):
    candidates = rank(small_tree, evidence({"R1": (1, 3)}))
    assert [(item.haplogroup, item.score) for item in candidates] == [("R1", -2)]


@pytest.mark.parametrize(
    ("children", "reason"),
    [
        ({"R1": (0, 1), "R2": (0, 1)}, "all_children_negative"),
        ({"R1": (0, 1)}, "partial_or_conflicting_child_evidence"),
        ({"R1": (1, 2), "R2": (0, 1)}, "partial_or_conflicting_child_evidence"),
    ],
)
def test_immediate_child_stop_reasons(small_tree, children, reason):
    candidates = rank(small_tree, evidence({"R": (3, 0), **children}))
    assert candidates[0].haplogroup == "R"
    assert candidates[0].stop_reason == reason


def test_analyze_engines_share_evidence_and_leave_default_bytes_unchanged(
    tmp_path, native_tables
):
    source = tmp_path / "sample.cfa"
    sequence = list("N" * 180)
    for pos, base in [
        (100, "G"),
        (110, "G"),
        (120, "G"),
        (130, "G"),
        (140, "A"),
        (150, "A"),
    ]:
        sequence[pos - 1] = base
    source.write_text(">chrY\n" + "".join(sequence) + "\n")
    default = tmp_path / "default"
    explicit = tmp_path / "explicit"
    clade = tmp_path / "clade"
    analysis.analyze(source, default, build="hg38")
    analysis.analyze(source, explicit, build="hg38", engine="yleaf")
    report_path = analysis.analyze(
        source, clade, build="hg38", engine="clade-finder", extra_trees=("ftdna",)
    )
    for path in default.rglob("*"):
        if path.is_file():
            # run.json contains the report's destination; all other bytes match.
            if path.name == "run.json":
                left = json.loads(path.read_text())
                right = json.loads((explicit / path.relative_to(default)).read_text())
                left["tree_calls"][0].pop("report")
                right["tree_calls"][0].pop("report")
                assert left == right
            else:
                assert (
                    path.read_bytes()
                    == (explicit / path.relative_to(default)).read_bytes()
                )
    assert (default / "sample" / "sample.out").read_bytes() == (
        clade / "sample" / "sample.out"
    ).read_bytes()
    report = json.loads(report_path.read_text())
    assert report["citation"] == (
        "Clade Finder-style scoring (independent implementation; formula documented here; "
        "not a parity claim with YSEQ's tool)"
    )
    assert report["formula"] == "path_positives - path_negatives"
    assert [entry["id"] for entry in report["tree_calls"]] == ["yfull", "ftdna"]
    assert report["tree_calls"][0]["status"] == "called"
    assert report["tree_calls"][0]["haplogroup"] == "R1b1"
    assert report["tree_calls"][0]["score"] == 4
    assert not (clade / "hg_prediction.hg").exists()
    result = CommandResult(command="lineage y")
    with collecting(result):
        result.add_output(report_path, "haplogroup_report")
        result.set_details(report)
    Draft202012Validator(load_schema()).validate(result.to_dict())


@pytest.mark.parametrize("terminal", ["GG", "NN"])
def test_cli_clade_finder_output_contract(tmp_path, terminal):
    from tests.cli_helpers import run_wgsextract

    tree = tmp_path / "tree.json"
    tree.write_text(json.dumps({Tree.ROOT_KEY: ["R"], "R": []}))
    panel = tmp_path / "positions.txt"
    panel.write_text("Y\tM1\tR\t1\tA>G\tA\tG\nY\tM2\tR\t2\tA>G\tA\tG\n")
    source = tmp_path / "sample.cfa"
    source.write_text(">chrY\n" + terminal + "\n")
    output = tmp_path / "results"
    result = CommandResult(command="lineage y")
    with collecting(result):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            str(source),
            "--build",
            "hg38",
            "--tree-file",
            str(tree),
            "--pos-file",
            str(panel),
            "--outdir",
            str(output),
            "--force",
            "--engine",
            "clade-finder",
        )
    report_path = output / "clade_finder" / "clade_finder.json"
    report = json.loads(report_path.read_text())
    stdout = result.text
    assert report["citation"] in stdout
    assert f"Report: {report_path}" in stdout
    assert '"tree_calls"' not in stdout
    assert report["tree_calls"][0]["status"] in stdout
    if terminal == "GG":
        assert report["tree_calls"][0]["candidates"][0]["derived_markers"] == [
            "M1",
            "M2",
        ]
    assert result.details == report
    assert report["tree_calls"][0]["status"] == (
        "called" if terminal == "GG" else "no_positive_evidence"
    )
    assert result.metrics.get("haplogroup") == ("R" if terminal == "GG" else None)
    assert "qc_score" not in result.metrics
    Draft202012Validator(load_schema()).validate(result.to_dict())


@needs_htslib
@pytest.mark.parametrize("assume_reference", [False, True])
def test_assume_reference_missing_calls_score_zero(tmp_path, assume_reference):
    from pathlib import Path

    from tests.htslib_helpers import write_fasta
    from tests.test_lineage_haplogroups import _vcf
    from wgsextract_cli.ydna.yleaf_native.custom_trees import file_tree

    tree_path = tmp_path / "tree.json"
    tree_path.write_text(json.dumps({Tree.ROOT_KEY: ["R"], "R": ["R1"], "R1": []}))
    panel = tmp_path / "positions.txt"
    panel.write_text(
        "Y\tM100\tR\t100\tA>G\tA\tG\n"
        "Y\tM110\tR1\t110\tA>G\tA\tG\n"
        "Y\tM120\tR1\t120\tA>G\tA\tG\n"
        "Y\tM130\tR1\t130\tA>G\tA\tG\n"
    )
    tree = file_tree(tree_path, panel, "hg38")
    reference = write_fasta(tmp_path / "reference.fa", {"chrY": "A" * 129 + "G"})
    vcf = _vcf(
        tmp_path / "sample.vcf.gz",
        {"chrY": 130},
        "chrY\t110\t.\tA\tG\t60\tPASS\t.\tGT:DP:GQ\t1:20:60\n"
        "chrY\t120\t.\tA\t.\t60\tPASS\t.\tGT:DP:GQ\t0:20:60\n",
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n',
    )
    report_path = analysis.analyze(
        Path(vcf),
        tmp_path / "results",
        build="hg38",
        tree=tree,
        extra_trees=(tree,),
        reference=reference,
        assume_reference=assume_reference,
        engine="clade-finder",
    )
    report = json.loads(report_path.read_text())
    assert report["assume_reference"] is assume_reference
    assert report["reference_inference"] is True
    assert report["min_reads"] == 10
    assert report["base_quality"] == 20
    assert report["base_majority"] == 90
    assert report["ancient"] is False
    for entry in report["tree_calls"]:
        assert entry["status"] == "called"
        assert entry["score"] == 0
        candidate = entry["candidates"][0]
        assert candidate["haplogroup"] == "R1"
        assert [
            (branch["positives"], branch["negatives"]) for branch in candidate["path"]
        ] == [(0, 0), (0, 0), (1, 1)]


@pytest.mark.parametrize("tree_links", [False, True])
def test_cli_clade_finder_tree_links_use_terminal_marker(
    tmp_path, native_tables, tree_links
):
    from tests.cli_helpers import run_wgsextract

    source = tmp_path / "sample.cfa"
    source.write_text(">chrY\n" + "N" * 129 + "G" + "N" * 50 + "\n")
    result = CommandResult(command="lineage y")
    with collecting(result):
        run_wgsextract(
            "lineage", "y", "--input", str(source), "--build", "hg38",
            "--outdir", str(tmp_path / "results"), "--force", "--engine", "clade-finder",
            *(["--tree-links"] if tree_links else []),
        )  # fmt: skip
    assert result.metrics["haplogroup"] == "R1b1"
    assert ("https://www.yfull.com/tree/M-leaf/" in result.text) is tree_links
    assert "https://www.yfull.com/tree/R1b1/" not in result.text
