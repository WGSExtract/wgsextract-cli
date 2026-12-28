"""Independent Clade Finder-style rules on matched native tree evidence."""

import json
from collections.abc import Callable
from contextvars import Context
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests._vcf_cli_helpers import fast_run_wgsextract
from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import packaged_templates as packaged_templates
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.results import CommandResult, collecting, load_schema
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.ydna.clade_finder import agreement, prediction, rank
from wgsextract_cli.ydna.microarray_calls import STRAND_AMBIGUOUS, read_microarray_y
from wgsextract_cli.ydna.yleaf_native import analysis
from wgsextract_cli.ydna.yleaf_native.markers import Marker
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
    assert result["alternatives"] == []


def test_alternatives_give_the_best_score_on_another_branch(small_tree):
    calls = evidence({"R": (2, 0), "R1": (2, 0), "R2": (1, 0), "C": (1, 0)})
    result = prediction(small_tree, calls)
    assert (result["haplogroup"], result["score"]) == ("R1", 4)
    assert result["alternatives"] == [{"haplogroup": "R2", "score": 3}]


@pytest.mark.parametrize("counts", [{}, {"R": (0, 2)}])
def test_no_positive_evidence_has_no_candidate(small_tree, counts):
    assert prediction(small_tree, evidence(counts)) == {
        "haplogroup": "NA",
        "status": "no_positive_evidence",
        "score": None,
        "common_ancestor": None,
        "candidates": [],
        "alternatives": [],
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
    assert ("https://www.yfull.com/tree/R1b1/" in result.text) is tree_links
    assert "https://www.yfull.com/tree/M-leaf/" not in result.text


@pytest.mark.parametrize(
    ("yleaf", "counts", "status", "relations"),
    [
        ("R1", {"R1": (2, 0)}, "agree", ["same"]),
        ("R1", {"R": (2, 0)}, "compatible", ["ancestor"]),
        ("R", {"R1": (2, 0)}, "compatible", ["descendant"]),
        ("R1", {"R1": (1, 0), "R2": (1, 0)}, "mixed", ["same", "other_branch"]),
        ("C", {"R1": (2, 0)}, "disagree", ["other_branch"]),
        ("NA", {"R1": (2, 0)}, "not_compared", []),
        ("R1", {}, "not_compared", []),
    ],
)
def test_agreement_with_yleaf(small_tree, yleaf, counts, status, relations):
    result = agreement(small_tree, yleaf, prediction(small_tree, evidence(counts)))
    assert result["status"] == status
    assert [item["relation"] for item in result["clade_finder"]] == relations


HEADER = (
    "# This data file generated by 23andMe at: Thu Jan 01 00:00:00 2019\n"
    "# We are using reference human assembly build 37\n"
)
# Positives down to R1b1 in the synthetic tables; R1b2 and C are negative.
Y_CALLS = {100: "G", 110: "G", 120: "G", 130: "G", 140: "A", 150: "A"}


def microarray(path, calls=None, *, header=HEADER, extra=""):
    rows = "".join(
        f"rs{pos}\tY\t{pos}\t{gt}\n" for pos, gt in (calls or Y_CALLS).items()
    )
    path.write_text(
        f"{header}# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t500\tAA\n{rows}{extra}"
    )
    return path


@pytest.fixture
def lineage_y(packaged_templates: Context) -> Callable[..., CommandResult]:
    def run(source: Path, output: Path, *args: str) -> CommandResult:
        result = CommandResult(command="lineage y")
        with collecting(result):
            fast_run_wgsextract(
                "lineage", "y", "--input", str(source), "--outdir", str(output), *args
            )
        return result

    def run_cached(source: Path, output: Path, *args: str) -> CommandResult:
        return packaged_templates.copy().run(run, source, output, *args)

    return run_cached


def test_cli_microarray_file_uses_clade_finder(tmp_path, native_tables, lineage_y):
    source = microarray(tmp_path / "kit.txt")
    result = lineage_y(source, tmp_path / "results", "--tree", "yfull,ftdna")
    report = json.loads(
        (tmp_path / "results" / "clade_finder" / "clade_finder.json").read_text()
    )
    assert result.details == report
    assert result.metrics["haplogroup"] == "R1b1"
    assert [
        (entry["id"], entry["haplogroup"], entry["score"])
        for entry in report["tree_calls"]
    ] == [("yfull", "R1b1", 4), ("ftdna", "R1b1", 4)]
    assert report["build"] == "hg19"
    assert report["microarray"] == {
        "format": "23andMe",
        "build_evidence": "file header",
        "y_positions": {"total": 6, "called": 6},
    }
    # A microarray file has no reads, so read thresholds don't describe it.
    assert (report["min_reads"], report["base_quality"], report["base_majority"]) == (
        None,
        None,
        None,
    )
    assert not (tmp_path / "results" / "yleaf").exists()
    assert "6 of 6 chrY positions usable" in result.text
    Draft202012Validator(load_schema()).validate(result.to_dict())


@pytest.mark.parametrize(
    ("genotype", "extra", "reason"),
    [
        ("--", "", "No call"),
        ("AG", "", "Heterozygous Y genotype"),
        ("II", "", "Insertion/deletion code"),
        ("G", "i130\tY\t130\tA\n", "Conflicting probes"),
    ],
)
def test_uncertain_microarray_calls_stay_unknown(
    tmp_path, native_tables, lineage_y, genotype, extra, reason
):
    source = microarray(tmp_path / "kit.txt", {**Y_CALLS, 130: genotype}, extra=extra)
    result = lineage_y(source, tmp_path / "results")
    (call,) = result.details["tree_calls"]
    assert (call["haplogroup"], call["score"]) == ("R1b", 3)
    assert {
        child["haplogroup"]: (child["positives"], child["negatives"])
        for child in call["candidates"][0]["child_evidence"]
    } == {"R1b1": (0, 0), "R1b2": (0, 1)}
    failed = (tmp_path / "results" / "clade_finder" / "kit" / "kit.fmf").read_text()
    assert [line for line in failed.splitlines() if "\t130\t" in line][0].endswith(
        reason
    )


def test_strand_ambiguous_markers_are_masked(tmp_path):
    calls = read_microarray_y(microarray(tmp_path / "kit.txt", {100: "A", 110: "A"}))
    masked = calls.for_markers(
        [
            Marker("Y", "M1", "R", 100, "T->A", "T", "A"),
            Marker("Y", "M2", "R", 110, "G->A", "G", "A"),
        ]
    )
    assert masked.calls[100].description == STRAND_AMBIGUOUS
    assert (masked.calls[110].base, masked.calls[110].description) == ("A", "")
    assert masked.strand_ambiguous_markers == 1


@pytest.mark.parametrize(
    ("header", "calls", "args", "error", "match"),
    [
        ("# 23andMe\n", None, (), UsageError, "does not establish its genome build"),
        (HEADER.replace("37", "36"), None, (), UsageError, "microarray liftover"),
        (HEADER, None, ("--build", "hg38"), UsageError, "--build hg38 conflicts"),
        (
            HEADER + "# strand: reverse\n",
            None,
            (),
            UsageError,
            "forward-strand genotypes",
        ),
        (HEADER + "# build 38\n", None, (), UsageError, "more than one genome build"),
        (
            HEADER + "# Genome build: GRCh38\n",
            None,
            ("--build", "hg19"),
            UsageError,
            "more than one genome build",
        ),
        (HEADER, {100: "--"}, (), WGSExtractError, "no Y-chromosome markers"),
        (HEADER, None, ("--engine", "yleaf"), UsageError, "sequencing data"),
        (HEADER, None, ("--cross-check",), UsageError, "sequencing data"),
    ],
)
def test_microarray_refusals(
    tmp_path, native_tables, lineage_y, header, calls, args, error, match
):
    source = microarray(tmp_path / "kit.txt", calls, header=header)
    with pytest.raises(error, match=match):
        lineage_y(source, tmp_path / "results", *args)


@pytest.mark.parametrize(
    ("declaration", "forward"),
    [
        ("#strand: reverse", False),
        ("#Strand:Reverse", False),
        ("##  strand  =  minus", False),
        ("# strand: -", False),
        ("# strand: forward\n# strand: reverse", False),
        ("# strand: forward\n# Genotypes are on the reverse strand.", False),
        ("# Genotypes are on the negative strand.", False),
        ("#strand:  Forward", True),
        ("# strand: plus", True),
    ],
)
def test_strand_declarations_outrank_the_vendor(tmp_path, declaration, forward):
    source = microarray(tmp_path / "kit.txt", header=f"{HEADER}{declaration}\n")
    if forward:
        assert read_microarray_y(source).positions["called"] == 6
    else:
        with pytest.raises(UsageError, match="forward-strand genotypes"):
            read_microarray_y(source)


def write_tree(folder, name, tree, markers):
    from wgsextract_cli.ydna.yleaf_native.custom_trees import file_tree

    path = folder / f"{name}.json"
    path.write_text(json.dumps(tree))
    panel = folder / f"{name}.txt"
    panel.write_text(
        "".join(
            f"Y\tM{pos}-{hg}\t{hg}\t{pos}\t{anc}->{der}\t{anc}\t{der}\n"
            for hg, pos, anc, der in markers
        )
    )
    return file_tree(path, panel, "hg19")


@pytest.mark.parametrize("genotype", ["G", "C"])
def test_position_shared_by_clades_with_different_alleles_is_not_scored(
    tmp_path, genotype
):
    # Whichever allele is seen matches one clade only, but the site is recurrent.
    tree = write_tree(
        tmp_path,
        "tree",
        {Tree.ROOT_KEY: ["R", "C"], "R": [], "C": []},
        [("R", 130, "A", "G"), ("C", 130, "A", "C")],
    )
    source = microarray(tmp_path / "kit.txt", {130: genotype})
    report = json.loads(
        analysis.analyze(
            source,
            tmp_path / "kit",
            build="hg19",
            tree=tree,
            extra_trees=(tree,),
            engine="clade-finder",
            microarray=read_microarray_y(source),
        ).read_text()
    )
    assert [entry["status"] for entry in report["tree_calls"]] == [
        "no_positive_evidence",
        "no_positive_evidence",
    ]

    # Yleaf's own call keeps upstream's behaviour.
    sequence = tmp_path / "sample.cfa"
    sequence.write_text(">chrY\n" + "N" * 129 + genotype + "\n")
    output = tmp_path / "yleaf"
    analysis.analyze(sequence, output, build="hg19", tree=tree, cross_check=True)
    (agreed,) = json.loads((output / "run.json").read_text())["engine_agreement"]
    assert agreed["yleaf"] == {"G": "R", "C": "C"}[genotype]
    assert agreed["status"] == "not_compared"


def test_secondary_tree_does_not_mask_the_primary_trees_calls(tmp_path):
    nodes = {Tree.ROOT_KEY: ["R"], "R": []}
    primary = write_tree(tmp_path, "primary", nodes, [("R", 100, "A", "G")])
    # C/G can't reveal a strand error, so only this tree must ignore the site.
    secondary = write_tree(tmp_path, "secondary", nodes, [("R", 100, "C", "G")])
    source = microarray(tmp_path / "kit.txt", {100: "G"})

    def calls(*extra):
        path = analysis.analyze(
            source,
            tmp_path / f"out{len(extra)}",
            build="hg19",
            tree=primary,
            extra_trees=extra,
            engine="clade-finder",
            microarray=read_microarray_y(source),
        )
        return json.loads(path.read_text())["tree_calls"]

    (alone,) = calls()
    first, second = calls(secondary)
    assert alone["haplogroup"] == "R"
    assert first == alone
    assert second["status"] == "no_positive_evidence"
    assert (first["strand_ambiguous_markers"], second["strand_ambiguous_markers"]) == (
        0,
        1,
    )


def test_microarray_without_a_stated_build_accepts_an_explicit_one(
    tmp_path, native_tables, lineage_y
):
    source = microarray(tmp_path / "kit.txt", header="# 23andMe\n")
    result = lineage_y(source, tmp_path / "results", "--build", "hg19")
    assert result.metrics["haplogroup"] == "R1b1"
    assert result.details["microarray"]["build_evidence"] == "explicit build"


def test_female_microarray_file_stops_at_the_y_gate(tmp_path, native_tables, lineage_y):
    x = "".join(f"x{n}\tX\t{5_000_000 + n}\tAG\n" for n in range(300))
    y = "".join(f"y{n}\tY\t{7_000_000 + n}\t--\n" for n in range(300))
    source = microarray(tmp_path / "kit.txt", {100: "--"}, extra=x + y)
    with pytest.raises(CodedError, match="No Y chromosome detected"):
        lineage_y(source, tmp_path / "results")


def test_cross_check_keeps_yleaf_as_the_main_result(tmp_path, native_tables, lineage_y):
    sequence = list("N" * 180)
    for pos, base in Y_CALLS.items():
        sequence[pos - 1] = base
    source = tmp_path / "sample.cfa"
    source.write_text(">chrY\n" + "".join(sequence) + "\n")
    args = ("--build", "hg38", "--tree", "yfull,ftdna")
    plain = lineage_y(source, tmp_path / "plain", *args)
    checked = lineage_y(source, tmp_path / "checked", *args, "--cross-check")
    assert "engine_agreement" not in plain.metrics
    assert checked.metrics == {**plain.metrics, "engine_agreement": "agree"}
    assert [
        (entry["id"], entry["status"], entry["yleaf"])
        for entry in checked.details["engine_agreement"]
    ] == [("yfull", "agree", "R1b1"), ("ftdna", "agree", "R1b1")]
    report = tmp_path / "checked" / "yleaf" / "clade_finder.json"
    assert json.loads(report.read_text())["tree_calls"][0]["haplogroup"] == "R1b1"
    Draft202012Validator(load_schema()).validate(checked.to_dict())
    # A later run without the check must not leave its report behind.
    lineage_y(source, tmp_path / "checked", *args)
    assert not report.exists()


def test_missing_table_check_uses_the_microarray_build(tmp_path, monkeypatch):
    import argparse

    from wgsextract_cli.core.ref_library.needs import yleaf_need
    from wgsextract_cli.ydna.yleaf_native import trees

    builds = []

    def assets(_tree, build, _library, **_kwargs):
        builds.append(build)
        return []

    monkeypatch.setattr(trees, "tree_download_assets", assets)
    source = microarray(tmp_path / "kit.txt")
    yleaf_need("lineage y", argparse.Namespace(input=str(source)))
    assert builds == ["hg19"]


@pytest.mark.parametrize("extra", ["--assume-reference", "--engine=clade-finder"])
def test_cross_check_needs_yleaf_and_measured_calls(
    tmp_path, native_tables, lineage_y, extra
):
    source = tmp_path / "sample.cfa"
    source.write_text(">chrY\n" + "N" * 180 + "\n")
    with pytest.raises(UsageError, match="--cross-check"):
        lineage_y(source, tmp_path / "results", "--cross-check", extra)
