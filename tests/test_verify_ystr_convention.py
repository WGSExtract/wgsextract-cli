"""Y-STR convention check against FamilyTreeDNA results (verify_ystr_convention)."""

import csv
import subprocess
from pathlib import Path

import pytest

from scripts.verify_ystr_convention import main, read_ftdna


def _ystr_tsv(path: Path, values: dict[str, str]) -> Path:
    """A minimal ``<sample>.ystr.tsv``: given markers called, DYS390 not."""
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(("marker", "value", "status"))
        writer.writerow(("DYS390", "", "low_support"))
        for marker, value in values.items():
            writer.writerow((marker, value, "called"))
    return path


def _wide_csv(path: Path, values: dict[str, str]) -> Path:
    path.write_text(
        ",".join(values) + "\n" + ",".join(values.values()) + "\n", encoding="utf-8"
    )
    return path


def _table(path: Path) -> dict[str, dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return {r["marker"]: r for r in csv.DictReader(f, delimiter="\t")}


def test_read_ftdna_accepts_ftdna_spellings_and_layouts(tmp_path):
    wide = _wide_csv(
        tmp_path / "wide.csv",
        {"Kit": "1", "DYS 393": "13", "DYS390": "24", "DYS394": "14",
         "DYS385a": "11", "DYS385b": "14", "GATA H4": "11", "DYS464": "15-15-17-17",
         "DYS458": "17.2", "CDY": "null"},
    )  # fmt: skip
    found = read_ftdna(wide)
    assert found["DYS393"] == ["13"]
    assert found["DYS19"] == ["14"]
    assert found["DYS385"] == ["11", "14"]
    assert found["Y-GATA-H4"] == ["11"]
    assert found["DYS464"] == ["15", "15", "17", "17"]
    assert found["DYS458"] == ["17.2"]
    assert "CDY" not in found

    long = tmp_path / "long.tsv"
    long.write_text(
        "Marker\tValue\nDYS393\t13\nDYS390\t24\nDYS19\t14\nDYS391\t10\n"
        "DYS385\t11-14\nDYS426\t12\n",
        encoding="utf-8",
    )
    assert read_ftdna(long)["DYS385"] == ["11", "14"]


def test_read_ftdna_reads_the_first_of_two_tables(tmp_path):
    # FTDNA's 2015 Y-67 download: padded rows, then a second table whose
    # columns are labelled differently.
    export = tmp_path / "y67.csv"
    export.write_text(
        "DYS393,DYS390,DYS19,DYS391,DYS385,\n13,24,14,11,9-14,\n,,,,,\n"
        "DYS393,DYS390,DYS19,DYS391,DYS385a,DYS385b\n12,23,15,10,9,13\n",
        encoding="utf-8",
    )
    found = read_ftdna(export)
    assert (found["DYS393"], found["DYS385"]) == (["13"], ["9", "14"])


def test_read_ftdna_picks_the_manifest_kit_from_a_project_export(tmp_path):
    project = tmp_path / "project.csv"
    project.write_text(
        "Kit Number,DYS393,DYS390,DYS19,DYS391,DYS385\n"
        "111111,13,24,14,10,11-14\n"
        "222222,12,23,15,11,11-15\n",
        encoding="utf-8",
    )
    assert read_ftdna(project, "222222")["DYS393"] == ["12"]
    with pytest.raises(SystemExit, match="set ftdna_kit"):
        read_ftdna(project)


def test_verdicts_separate_offsets_from_calling_errors(tmp_path, capsys):
    # Man A has a Big Y and a WGS; men B and C one WGS each.
    truth = {
        "A": {"DYS393": "13", "DYS385": "11-14", "DYS607": "15", "DYS472": "8",
              "DYS531": "11", "DYS390": "24", "DYS510": "17"},
        "B": {"DYS393": "12", "DYS385": "13-13", "DYS607": "16", "DYS472": "9",
              "DYS531": "11", "DYS390": "23", "DYS510": "18"},
        "C": {"DYS393": "13", "DYS385": "11-15", "DYS607": "17", "DYS472": "8",
              "DYS531": "11", "DYS390": "24"},
    }  # fmt: skip
    ours = {
        # DYS607 is one short of FTDNA in every man: a convention offset.
        # DYS472 is right in A and C but off in B: a calling error.
        # DYS531 is offset too, but every man has the same allele.
        "bigy-a": {"DYS393": "13", "DYS385a": "11", "DYS385b": "14",
                   "DYS607": "14", "DYS472": "8", "DYS531": "10", "DYS510": "17"},
        "wgs-a": {"DYS393": "13", "DYS385a": "11", "DYS385b": "14",
                  "DYS607": "14", "DYS472": "8", "DYS531": "10", "DYS510": "16"},
        "wgs-b": {"DYS393": "12", "DYS385a": "13", "DYS385b": "13",
                  "DYS607": "15", "DYS472": "7", "DYS531": "10", "DYS510": "18"},
        "wgs-c": {"DYS393": "13", "DYS385a": "11", "DYS385b": "15",
                  "DYS607": "16", "DYS472": "8", "DYS531": "10", "DYS510": "17"},
    }  # fmt: skip
    man = {"bigy-a": "A", "wgs-a": "A", "wgs-b": "B", "wgs-c": "C"}
    data = tmp_path / "data"
    data.mkdir()
    lines = ["sample\tman\tftdna\tystr_tsv"]
    for sample, values in ours.items():
        _ystr_tsv(data / f"{sample}.ystr.tsv", values)
        _wide_csv(data / f"{man[sample]}.csv", truth[man[sample]])
        lines.append(f"{sample}\t{man[sample]}\t{man[sample]}.csv\t{sample}.ystr.tsv")
    manifest = data / "manifest.tsv"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert main([str(manifest), "--out", str(tmp_path / "out")]) == 0
    markers = _table(tmp_path / "out/markers.tsv")
    assert (markers["DYS393"]["verdict"], markers["DYS393"]["confidence"]) == (
        "match",
        "confirmed",
    )
    assert markers["DYS393"]["men"] == "3"
    assert markers["DYS385"]["verdict"] == "match"
    assert markers["DYS607"]["verdict"] == "offset +1"
    assert markers["DYS607"]["confidence"] == "confirmed"
    assert markers["DYS607"]["ftdna_alleles"] == "3"
    assert markers["DYS472"]["verdict"] == "inconsistent"
    assert markers["DYS472"]["deltas"] == "+0x3,+2x1"
    assert (markers["DYS531"]["verdict"], markers["DYS531"]["confidence"]) == (
        "offset +1",
        "weak",
    )
    # Man A's Big Y and WGS disagree: a calling problem, named in the notes.
    assert markers["DYS510"]["verdict"] == "inconsistent"
    assert "man A: samples disagree" in markers["DYS510"]["notes"]
    assert markers["DYS510"]["no_ftdna"] == "1"
    assert markers["DYS390"]["verdict"] == "not called"
    assert markers["DYS390"]["no_call"] == "4"
    assert markers["CDY"]["verdict"] == "not callable"

    calibration = _table(tmp_path / "out/calibration.tsv")
    assert set(calibration) == {"DYS393", "DYS385", "DYS607"}
    assert calibration["DYS607"]["ftdna_minus_ours"] == "1"
    # The shareable calibration carries no genotypes.
    assert set(next(iter(calibration.values()))) == {
        "marker",
        "ftdna_minus_ours",
        "men",
        "ftdna_alleles",
        "current_source",
    }
    samples = (tmp_path / "out/samples.tsv").read_text(encoding="utf-8")
    assert "wgs-b\tB\tDYS472\t9\t7\t+2" in samples
    assert "DYS607" in capsys.readouterr().out


def test_a_failed_run_is_reported_without_stopping_the_others(
    tmp_path, monkeypatch, capsys
):
    data = tmp_path / "data"
    data.mkdir()
    _wide_csv(data / "A.csv", {"DYS393": "13", "DYS390": "24", "DYS19": "14",
                               "DYS391": "11", "DYS426": "12"})  # fmt: skip
    _ystr_tsv(data / "good.ystr.tsv", {"DYS393": "13"})
    (data / "bad.bam").write_bytes(b"")
    (data / "manifest.tsv").write_text(
        "sample\tman\tftdna\tystr_tsv\tinput\n"
        "good\tA\tA.csv\tgood.ystr.tsv\t\n"
        "bad\tA\tA.csv\t\tbad.bam\n",
        encoding="utf-8",
    )

    def failing_run(cmd, check):
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(subprocess, "run", failing_run)
    out = tmp_path / "out"
    assert main([str(data / "manifest.tsv"), "--out", str(out)]) == 1
    assert "Left out, y-str failed: bad" in capsys.readouterr().out
    assert _table(out / "markers.tsv")["DYS393"]["samples"] == "1"


def test_manifest_rows_need_a_man_and_a_source(tmp_path):
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text("sample\tman\tftdna\nwgs-a\tA\tA.csv\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="give input or ystr_tsv"):
        main([str(manifest), "--out", str(tmp_path / "out")])


def test_3156_a_manifest_without_samples_is_an_error(tmp_path):
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text("sample\tman\tftdna\tystr_tsv\n", encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(SystemExit, match="no samples"):
        main([str(manifest), "--out", str(out)])
    assert not out.exists()
