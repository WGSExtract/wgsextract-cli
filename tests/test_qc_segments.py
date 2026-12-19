"""Synthetic VCF pairs for qc segments (#2161), with no external sample data."""

from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from wgsextract_cli.api import qc
from wgsextract_cli.api._runtime import CommandFailed
from wgsextract_cli.commands.qc.segments import Block, assign_blocks
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server import operation_specs, operations

HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=1,length=248956422>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FILTER=<ID=LowQual,Description="Filtered">\n'
)


def write_vcf(
    path: Path, genotypes: list[str] | None, *, filters: dict[int, str] | None = None
) -> Path:
    rows = [HEADER]
    rows.append(
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
        + ("\tFORMAT\tsample" if genotypes is not None else "")
        + "\n"
    )
    for i in range(40):
        if genotypes is not None and genotypes[i] == "absent":
            continue
        pos = i // 4 * 100000 + i % 4 * 20000 + 10000
        filter_name = (filters or {}).get(i, "PASS")
        row = f"1\t{pos}\t.\tA\tG\t.\t{filter_name}\t."
        if genotypes is not None:
            row += "\tGT\t" + genotypes[i]
        rows.append(row + "\n")
    path.write_text("".join(rows), encoding="utf-8")
    return path


def compare(
    tmp_path: Path, a: list[str], b: list[str], *, filters: dict[int, str] | None = None
) -> tuple[dict, list[dict[str, str]], list[dict[str, str]]]:
    params = qc.QcSegmentsParams(
        input=write_vcf(tmp_path / "a.vcf", a),
        input2=write_vcf(tmp_path / "b.vcf", b, filters=filters),
        sites=write_vcf(tmp_path / "panel.vcf", None),
        outdir=tmp_path / "results",
        min_snps=4,
        min_mb=0.2,
        hard_match_snps=2,
    )
    result = qc.segments(params)
    assert result.status == "ok"
    folder = next((tmp_path / "results").glob("segments_*"))
    summary = json.loads((folder / "summary.json").read_text())
    with (folder / "segments.tsv").open() as source:
        segments = list(csv.DictReader(source, delimiter="\t"))
    with gzip.open(folder / "blocks.tsv.gz", "rt") as source:
        blocks = list(csv.DictReader(source, delimiter="\t"))
    return summary, segments, blocks


@needs_htslib
@pytest.mark.parametrize("genotype,full,half", [("0/0", 40, 0), ("0/1", 0, 40)])
def test_identical_and_half_identical_vcf_pairs(
    tmp_path: Path, genotype: str, full: int, half: int
) -> None:
    summary, segments, _blocks = compare(tmp_path, ["0/0"] * 40, [genotype] * 40)
    assert len(segments) == 1
    assert (segments[0]["start"], segments[0]["end"]) == ("1", "1000000")
    assert summary["segment_total_mb"] == 1.0
    assert summary["full_matches"] == full
    assert summary["half_matches"] == half
    assert summary["mismatches"] == 0
    assert summary["chromato_style"]["total_mb"] == pytest.approx(248.956422)
    assert (
        summary["chromato_style"]["label"]
        == "physical-length analogue (not cM; not Chromato output)"
    )


@needs_htslib
def test_unrelated_vcf_pair(tmp_path: Path) -> None:
    summary, segments, blocks = compare(tmp_path, ["0/0"] * 40, ["1/1"] * 40)
    assert segments == []
    assert summary["segment_total_mb"] == 0
    assert summary["mismatches"] == 40
    assert all(b["state"] == "unshared" for b in blocks)


@needs_htslib
def test_planted_segment(tmp_path: Path) -> None:
    b = ["1/1"] * 40
    b[12:28] = ["1|0"] * 16
    summary, segments, _blocks = compare(tmp_path, ["0/0"] * 40, b)
    assert len(segments) == 1
    assert (segments[0]["start"], segments[0]["end"]) == ("300001", "700000")
    assert summary["segment_total_mb"] == 0.4
    assert int(segments[0]["half"]) == 16


@needs_htslib
def test_unknown_sites_are_not_evidence(tmp_path: Path) -> None:
    b = ["0/0"] * 40
    b[8:12] = ["./.", "0/.", "absent", "0"]
    b[12] = "0/0"  # A filtered matching genotype is also unknown.
    summary, segments, blocks = compare(
        tmp_path, ["0/0"] * 40, b, filters={12: "LowQual"}
    )
    assert summary["unknown_sites"] == 5
    assert summary["full_matches"] == 35
    assert summary["half_matches"] == summary["mismatches"] == 0
    assert blocks[2]["state"] == "unknown"
    assert (
        int(blocks[2]["full"])
        == int(blocks[2]["half"])
        == int(blocks[2]["mismatch"])
        == 0
    )
    assert len(segments) == 1


@needs_htslib
def test_all_unknown_has_no_segments_or_analogue(tmp_path: Path) -> None:
    summary, segments, _blocks = compare(tmp_path, ["./."] * 40, ["./."] * 40)
    assert segments == []
    assert (
        summary["full_matches"] == summary["half_matches"] == summary["mismatches"] == 0
    )
    assert summary["unknown_sites"] == 40
    assert summary["chromato_style"]["total_mb"] is None


def test_binomial_assignment_ties_choose_earliest_split(tmp_path: Path) -> None:
    params = qc.QcSegmentsParams(
        input=tmp_path / "a", input2=tmp_path / "b", sites=tmp_path / "panel"
    )
    blocks = [
        Block("1", 1, 100000, full=100),
        Block("1", 100001, 200000, unknown=5),
        Block("1", 200001, 300000, mismatch=100),
    ]
    assign_blocks(blocks, params)
    assert [b.state for b in blocks] == ["shared", "unknown", "unshared"]
    # Equal models force a tie even for a called soft block.
    object.__setattr__(params, "unshared_mismatch_rate", params.shared_mismatch_rate)
    blocks.insert(1, Block("1", 50001, 60000, full=1))
    assign_blocks(blocks, params)
    assert blocks[1].state == "unshared"


def test_segments_operation_is_typed() -> None:
    assert operations.find("qc/segments").params is qc.QcSegmentsParams
    assert operation_specs.find_spec("qc/segments").params is qc.QcSegmentsParams


def test_invalid_thresholds(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="shared-mismatch-rate"):
        qc.QcSegmentsParams(
            input=tmp_path / "a",
            input2=tmp_path / "b",
            sites=tmp_path / "panel",
            shared_mismatch_rate=0.2,
        )


@needs_htslib
def test_variants_only_without_af_is_refused(tmp_path: Path) -> None:
    params = qc.QcSegmentsParams(
        input=write_vcf(tmp_path / "a.vcf", ["0/1"] * 20 + ["absent"] * 20),
        input2=write_vcf(tmp_path / "b.vcf", ["0/1"] * 20 + ["absent"] * 20),
        sites=write_vcf(tmp_path / "panel.vcf", None),
        outdir=tmp_path / "results",
    )
    with pytest.raises(
        CommandFailed, match="Absent sites cannot be treated as reference"
    ) as error:
        qc.segments(params)
    assert isinstance(error.value.__cause__, UsageError)
    assert list((tmp_path / "results").glob("segments_*")) == []
