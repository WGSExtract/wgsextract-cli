"""#3173: only reordered alignments may report QUAL/PL outside exact parity."""

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.compare_reordered_calls import compare_vcfs, main
from tests.htslib_helpers import needs_tools

HEADER = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
ROW = "ref\t353\t.\tC\tCA\t73.0009\t.\tDP=2\tGT:PL:DP:AD\t1/1:73,6,0:2:0,2\n"
CHANGED = ROW.replace("73.0009", "61.0008").replace("73,6,0", "61,6,0")


@pytest.mark.parametrize("reordered", [False, True])
def test_compare_reordered_calls_confidence_is_reported_not_silently_dropped(reordered):
    report = io.StringIO()
    accepted = compare_vcfs(
        io.StringIO(HEADER + ROW),
        io.StringIO(HEADER + CHANGED),
        report,
        reordered_alignments=reordered,
    )
    assert accepted is reordered
    detail, summary = map(json.loads, report.getvalue().splitlines())
    assert detail["confidence"] == {
        "left": {"QUAL": "73.0009", "PL": ["73,6,0"]},
        "right": {"QUAL": "61.0008", "PL": ["61,6,0"]},
    }
    assert summary["summary"]["confidence_differing_rows"] == 1
    assert summary["summary"]["equivalent"] is reordered


@pytest.mark.parametrize(
    "column,value",
    [
        (0, "other"),
        (1, "354"),
        (2, "rs1"),
        (3, "A"),
        (4, "CAA"),
        (6, "LowQual"),
        (7, "DP=3"),
        (8, "GT:PL:DP:XX"),
        (9, "0/1:61,6,0:2:0,2"),
        (9, "1/1:61,6,0:3:0,2"),
        (9, "1/1:61,6,0:2:1,1"),
    ],
)
def test_compare_reordered_calls_other_fields_remain_exact(column, value):
    fields = CHANGED.rstrip().split("\t")
    fields[column] = value
    report = io.StringIO()
    assert not compare_vcfs(
        io.StringIO(HEADER + ROW),
        io.StringIO(HEADER + "\t".join(fields) + "\n"),
        report,
        reordered_alignments=True,
    )
    assert (
        json.loads(report.getvalue().splitlines()[-1])["summary"]["rejected_rows"] == 1
    )


@pytest.mark.parametrize(
    "other", [HEADER, HEADER + ROW + ROW, HEADER.replace("HG002", "other") + ROW]
)
def test_compare_reordered_calls_record_counts_and_sample_identity_are_exact(other):
    assert not compare_vcfs(
        io.StringIO(HEADER + ROW),
        io.StringIO(other),
        io.StringIO(),
        reordered_alignments=True,
    )


def test_compare_reordered_calls_checks_every_sample_and_reports_missing_pl():
    header = HEADER.rstrip() + "\tsecond\n"
    left = header + ROW.rstrip() + "\t0/1:0,6,73:2:1,1\n"
    right = left.replace("0/1:0,6,73", "0/1:.")
    report = io.StringIO()
    assert compare_vcfs(
        io.StringIO(left), io.StringIO(right), report, reordered_alignments=True
    )
    assert json.loads(report.getvalue().splitlines()[0])["confidence"]["right"][
        "PL"
    ] == ["73,6,0", "."]
    assert not compare_vcfs(
        io.StringIO(left),
        io.StringIO(right.replace("0/1:.", "1/1:.")),
        io.StringIO(),
        reordered_alignments=True,
    )


@pytest.mark.parametrize("reordered", [False, True])
def test_compare_reordered_calls_identical_body_ignores_only_metadata(reordered):
    report = io.StringIO()
    assert compare_vcfs(
        io.StringIO("##source=one\n" + HEADER + ROW),
        io.StringIO("##source=two\n" + HEADER + ROW),
        report,
        reordered_alignments=reordered,
    )
    assert json.loads(report.getvalue())["summary"]["differing_rows"] == 0


@pytest.mark.parametrize("reordered,expected", [(False, 1), (True, 0)])
def test_compare_reordered_calls_cli_requires_explicit_opt_in(
    tmp_path, monkeypatch, reordered, expected
):
    left, right, report = (
        tmp_path / name for name in ("left.vcf", "right.vcf", "report.jsonl")
    )
    left.write_text(HEADER + ROW)
    right.write_text(HEADER + CHANGED)
    argv = ["compare_reordered_calls", str(left), str(right), "--report", str(report)]
    if reordered:
        argv.append("--reordered-alignments")
    monkeypatch.setattr("sys.argv", argv)
    assert main() == expected
    assert (
        json.loads(report.read_text().splitlines()[-1])["summary"]["equivalent"]
        is reordered
    )


@needs_tools("samtools", "bcftools")
@pytest.mark.skipif(
    shutil.which("bash") is None, reason="The upstream reproduction uses Bash"
)
def test_compare_reordered_calls_public_four_read_reproduction(tmp_path):
    fixture = Path(__file__).parent / "fixtures/bcftools_overlap_order"
    subprocess.run(
        ["bash", str(fixture / "reproduce.sh"), str(tmp_path)],
        check=True,
        capture_output=True,
    )
    original = (tmp_path / "original.on.vcf").read_text()
    swapped = (tmp_path / "swapped.on.vcf").read_text()
    report = io.StringIO()
    assert not compare_vcfs(io.StringIO(original), io.StringIO(swapped), report)
    assert compare_vcfs(
        io.StringIO(original),
        io.StringIO(swapped),
        io.StringIO(),
        reordered_alignments=True,
    )
    detail = json.loads(report.getvalue().splitlines()[0])
    assert detail["confidence"] == {
        "left": {"QUAL": "73.0009", "PL": ["73,6,0"]},
        "right": {"QUAL": "61.0008", "PL": ["61,6,0"]},
    }
    original_sam = (tmp_path / "original.sam").read_text().splitlines()
    swapped_sam = (tmp_path / "swapped.sam").read_text().splitlines()
    assert original_sam[:5] == swapped_sam[:5]
    assert original_sam[5:] == swapped_sam[5:][::-1]
    with (
        (tmp_path / "original.off.vcf").open() as left,
        (tmp_path / "swapped.off.vcf").open() as right,
    ):
        assert compare_vcfs(left, right, io.StringIO())
