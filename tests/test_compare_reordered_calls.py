"""#3173: only reordered alignments may report QUAL/PL outside exact parity."""

import io
import json
import os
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
    assert summary["summary"]["compared_records"] == 1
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
@pytest.mark.parametrize("different_metadata", [False, True])
def test_compare_reordered_calls_identical_body_reports_metadata(
    reordered, different_metadata
):
    report = io.StringIO()
    assert compare_vcfs(
        io.StringIO("##source=one\n" + HEADER + ROW),
        io.StringIO(
            f"##source={'two' if different_metadata else 'one'}\n" + HEADER + ROW
        ),
        report,
        reordered_alignments=reordered,
    )
    summary = json.loads(report.getvalue())["summary"]
    assert summary["differing_rows"] == 0
    assert summary["metadata_differs"] is different_metadata
    assert summary["compared_records"] == 1


@pytest.mark.parametrize("reordered", [False, True])
@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "##fileformat=VCFv4.2\n",
        ROW,
        ROW + HEADER,
        HEADER + HEADER,
        HEADER + ROW + HEADER,
    ],
)
@pytest.mark.parametrize("side", ["left", "right", "both"])
def test_compare_reordered_calls_requires_one_header_before_records(
    reordered, invalid, side
):
    left = invalid if side in {"left", "both"} else HEADER + ROW
    right = invalid if side in {"right", "both"} else HEADER + ROW
    report = io.StringIO()
    with pytest.raises(ValueError, match="#CHROM"):
        compare_vcfs(
            io.StringIO(left),
            io.StringIO(right),
            report,
            reordered_alignments=reordered,
        )
    assert not any(
        "summary" in json.loads(line) for line in report.getvalue().splitlines()
    )


@pytest.mark.parametrize("reordered", [False, True])
def test_compare_reordered_calls_valid_zero_call_vcfs_report_zero_records(reordered):
    report = io.StringIO()
    assert compare_vcfs(
        io.StringIO(HEADER), io.StringIO(HEADER), report, reordered_alignments=reordered
    )
    summary = json.loads(report.getvalue())["summary"]
    assert summary["compared_records"] == 0
    assert summary["metadata_differs"] is False


@pytest.mark.parametrize(
    "right_row",
    [
        ROW.replace("GT:PL:DP:AD", "GT:DP:AD").replace("1/1:73,6,0:2:0,2", "1/1:2:0,2"),
        ROW.replace("GT:PL:DP:AD", "GT:DP:AD:PL").replace(
            "1/1:73,6,0:2:0,2", "1/1:2:0,2:73,6,0"
        ),
    ],
)
def test_compare_reordered_calls_format_keys_remain_exact(right_row):
    report = io.StringIO()
    assert not compare_vcfs(
        io.StringIO(HEADER + ROW),
        io.StringIO(HEADER + right_row),
        report,
        reordered_alignments=True,
    )
    assert (
        json.loads(report.getvalue().splitlines()[-1])["summary"]["rejected_rows"] == 1
    )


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


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("alias", ["same-path", "hardlink"])
def test_compare_reordered_calls_report_cannot_overwrite_input(
    tmp_path, monkeypatch, capsys, side, alias
):
    left, right = tmp_path / "left.vcf", tmp_path / "right.vcf"
    left.write_text(HEADER + ROW)
    right.write_text(HEADER + CHANGED)
    source = left if side == "left" else right
    report = source
    if alias == "hardlink":
        report = tmp_path / "report.jsonl"
        report.hardlink_to(source)
    monkeypatch.setattr(
        "sys.argv",
        ["compare_reordered_calls", str(left), str(right), "--report", str(report)],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "Report must not overwrite an input" in capsys.readouterr().err
    assert left.read_text() == HEADER + ROW
    assert right.read_text() == HEADER + CHANGED


@needs_tools("samtools", "bcftools")
@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="The upstream reproduction needs native POSIX Bash, not the Windows WSL launcher",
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
