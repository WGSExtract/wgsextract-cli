"""Y-STR benchmark against public lab typings (benchmark_ystr_lab)."""

import csv
import json
from collections import Counter
from pathlib import Path

import pytest

from scripts.benchmark_ystr_lab import (
    Called,
    MarkerResult,
    assembly_alleles,
    by_support,
    compare,
    read_calls,
    read_typings,
    write_report,
)


def _calls(path: Path, rows: list[tuple[str, str, str, str, int]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(("marker", "value", "nist_value", "status", "supporting_reads"))
        writer.writerows(rows)
    return path


def test_typings_skip_cells_without_one_clear_allele(tmp_path):
    path = tmp_path / "typings.txt"
    path.write_text(
        "#Lab: test\n"
        "Population\tSampleID\tYHaplogroup\tDYS19\tDYS458\tDYS385a\tDYS385b\t\n"
        "ASW\tNA1\tE1b\t15\t17.2\t16\t17\t\n"
        "ASW\tNA2\tE1b\t10/11\t\t16\t14(15)\t\n"
        "\t\t\t\t\t\t\n",
        encoding="utf-8",
    )
    typed, skipped = read_typings(path)
    assert typed == {
        "NA1": {"DYS19": ("15",), "DYS458": ("17.2",), "DYS385": ("16", "17")},
        "NA2": {},
    }
    assert skipped == {"ambiguous": 2, "untyped": 1}


def test_calls_are_compared_in_the_lab_convention(tmp_path):
    calls = read_calls(
        _calls(
            tmp_path / "s.ystr.tsv",
            [
                ("Y-GATA-H4", "11", "12", "called", 8),
                ("DYS458", "17.2", "17.2", "called", 5),
                ("DYS385a", "14", "14", "called", 4),
                ("DYS385b", "", "", "too_long", 0),
                ("DYS453", "11", "", "called", 3),
            ],
        )
    )
    truth = {
        "Y-GATA-H4": ("12",),
        "DYS458": ("17",),
        "DYS385": ("14", "18"),
        "DYS453": ("12",),
    }
    found = {r.marker: r for r in compare("ppy23", "S", truth, calls)}
    assert found["Y-GATA-H4"].deltas == (0,)
    assert found["DYS458"].deltas == (2,)
    assert found["DYS453"].deltas == (-4,)
    # One uncalled copy leaves the pair unscored: which copy it is isn't known.
    assert found["DYS385"].deltas == ()
    assert found["DYS385"].call.status == "too_long"


def test_each_copy_is_scored_under_its_own_reads(tmp_path):
    calls = read_calls(
        _calls(
            tmp_path / "s.ystr.tsv",
            [
                ("DYS385a", "11", "11", "called", 12),
                ("DYS385b", "15", "15", "called", 2),
            ],
        )
    )
    rows = compare("ppy23", "S", {"DYS385": ("11", "14")}, calls)
    bins = {label: (right, total) for label, right, total in by_support(rows)}
    assert bins["10+"] == (1, 1)
    assert bins["2"] == (0, 1)


@pytest.mark.parametrize(
    ("deltas", "verdict"),
    [
        ({0: 199, 4: 1}, "agrees"),
        ({-4: 95, 0: 5}, "offset -1"),
        ({0: 90, 4: 9, -4: 1}, "leans +1"),
        ({0: 90, 4: 5, -4: 5}, "scattered"),
        ({0: 90, 2: 10}, "leans +0.2"),
        ({0: 19}, "too few"),
        ({}, "not called"),
    ],
)
def test_verdict_separates_offsets_from_calling_errors(deltas, verdict):
    result = MarkerResult("ppy23", "DYS19", 4, deltas=Counter(deltas))
    assert result.verdict == verdict


def test_assembly_alleles_come_from_hg002s_y():
    alleles = assembly_alleles()
    # CHM13v2.0's DYS459 tracts are 36 and 32 bases: 9 and 8 repeats, sorted.
    assert alleles["DYS459"] == ("8", "9")
    # 8 bases shorter than GRCh38, whose allele is NIST 12 (FTDNA 11).
    assert alleles["Y-GATA-H4"] == ("10",)
    assert "DYS589" not in alleles


def test_report_scores_markers_without_a_mixed_up_sample(tmp_path):
    truth = dict.fromkeys(("DYS19", "DYS391", "DYS439", "DYS393"), ("12",))
    right = {name: Called(("12",), "called", (5,)) for name in truth}
    wrong = {name: Called(("13",), "called", (5,)) for name in truth}
    rows = compare("ppy23", "good", truth, right)
    rows += compare("ppy23", "swapped", truth, wrong)

    write_report(tmp_path, rows, Counter(), [])

    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["suspect_samples"] == {"swapped": {"mismatches": 4, "compared": 4}}
    assert summary["ppy23_all_men"]["agreement"] == 0.5
    assert summary["ppy23"]["agreement"] == 1.0
    with (tmp_path / "markers.tsv").open(encoding="utf-8", newline="") as f:
        table = list(csv.DictReader(f, delimiter="\t"))
    assert {row["deltas"] for row in table} == {""}
    with (tmp_path / "mismatches.tsv").open(encoding="utf-8", newline="") as f:
        flagged = list(csv.DictReader(f, delimiter="\t"))
    assert {row["suspect_sample"] for row in flagged} == {"yes"}


def test_fetch_reads_retries_a_remote_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from scripts import benchmark_ystr_lab as lab

    (tmp_path / "reads").mkdir()
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, 1800)
        if argv[1] == "view":
            Path(argv[argv.index("-o") + 1]).write_bytes(b"bam")

    monkeypatch.setattr(lab, "_run", run)
    result = lab.fetch_reads(
        "s", "https://example.org/s.bam", tmp_path / "loci", tmp_path, True
    )
    assert result.read_bytes() == b"bam"
    assert [argv[1] for argv in calls] == ["view", "view", "index"]
