"""Synthetic VCF pairs for qc segments (#2161), with no external sample data."""

from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

import pytest

from tests.home_isolation import isolate_home
from tests.htslib_helpers import needs_htslib
from wgsextract_cli.api import qc
from wgsextract_cli.api._runtime import CommandFailed
from wgsextract_cli.commands.ancestry import _relate_vcf
from wgsextract_cli.commands.qc import segments as segments_command
from wgsextract_cli.commands.qc.segments import (
    Block,
    Segment,
    assign_blocks,
    compare_sites,
)
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main
from wgsextract_cli.server import operation_specs, operations

HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=1,length=248956422>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FILTER=<ID=LowQual,Description="Filtered">\n'
)


def write_vcf(
    path: Path,
    genotypes: list[str] | None,
    *,
    filters: dict[int, str] | None = None,
    af: bool = False,
) -> Path:
    rows = [HEADER]
    if af:
        rows.append(
            '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele frequency">\n'
        )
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
        info = "AF=0.5" if af else "."
        row = f"1\t{pos}\t.\tA\tG\t.\t{filter_name}\t{info}"
        if genotypes is not None:
            row += "\tGT\t" + genotypes[i]
        rows.append(row + "\n")
    path.write_text("".join(rows), encoding="utf-8")
    return path


def compare(
    tmp_path: Path,
    a: list[str],
    b: list[str],
    *,
    filters: dict[int, str] | None = None,
    min_snps: int = 4,
    min_mb: float = 0.2,
) -> tuple[dict, list[dict[str, str]], list[dict[str, str]]]:
    params = qc.QcSegmentsParams(
        input=write_vcf(tmp_path / "a.vcf", a),
        input2=write_vcf(tmp_path / "b.vcf", b, filters=filters),
        sites=write_vcf(tmp_path / "panel.vcf", None, af=True),
        outdir=tmp_path / "results",
        min_snps=min_snps,
        min_mb=min_mb,
        hard_match_snps=2,
    )
    # Only whole-file density is supplied: this small panel cannot represent
    # the >100,000 off-panel records a full-genome VCF would contain.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_relate_vcf, "record_density", lambda *_: 500.0)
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
@pytest.mark.parametrize("entrypoint", ["api", "cli"])
def test_segments_expands_home_relative_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    # expanduser reads USERPROFILE on Windows and HOME elsewhere.
    isolate_home(monkeypatch, tmp_path)
    a = write_vcf(tmp_path / "a.vcf", ["0/0"] * 40)
    b = write_vcf(tmp_path / "b.vcf", ["0/0"] * 40)
    write_vcf(tmp_path / "panel.vcf", None, af=True)
    outdir = tmp_path / "results"
    if entrypoint == "api":
        result = qc.segments(
            qc.QcSegmentsParams(
                input=a, input2=b, sites=Path("~/panel.vcf"), outdir=outdir
            )
        )
        assert result.status == "ok"
    else:
        main(
            [
                "qc",
                "segments",
                "-i",
                str(a),
                "--input2",
                str(b),
                "--sites",
                "~/panel.vcf",
                "--outdir",
                str(outdir),
            ]
        )
    folder = next(outdir.glob("segments_*"))
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    assert summary["full_matches"] == 40
    assert summary["unknown_sites"] == 0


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
    assert (segments[0]["start"], segments[0]["end"]) == ("1", "1000000")


@needs_htslib
def test_2161_vcfs_with_no_shared_calls_are_refused(tmp_path: Path) -> None:
    """Each VCF is called at half of the panel, never where the other is."""
    with pytest.raises(CommandFailed, match="share no called autosomal SNPs"):
        compare(tmp_path, ["0/1", "./."] * 20, ["./.", "0/1"] * 20)
    assert not list(tmp_path.glob("results/segments_*"))


def test_a_chromosome_with_only_unknown_blocks_has_no_analogue() -> None:
    blocks = [
        Block("1", 1, 100_000, full=1),
        Block("2", 1, 100_000, unknown=5),
    ]
    lengths = {"1": 1_000_000, "2": 1_000_000}
    assert segments_command._physical_analogues(["1", "2"], blocks, [], lengths) == {
        "1": 0.0,
        "2": None,
    }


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


def segment_params(tmp_path: Path, **thresholds: int | float) -> qc.QcSegmentsParams:
    return qc.QcSegmentsParams(
        input=tmp_path / "a",
        input2=tmp_path / "b",
        sites=tmp_path / "panel",
        **thresholds,
    )


@pytest.mark.parametrize("unknown_positions", [[], [200010, 600010, 610010]])
def test_gap_splits_do_not_duplicate_blocks(
    tmp_path: Path, unknown_positions: list[int]
) -> None:
    positions = sorted([10010, 620010, *unknown_positions])
    sites = [_relate_vcf.Site("1", p, "A", "G", None) for p in positions]
    calls = {("1", p): ("A", "G") for p in [10010, 620010]}
    blocks, segments = compare_sites(
        sites,
        calls,
        calls,
        {"1": 248956422},
        segment_params(tmp_path, min_snps=1, min_mb=0.01, hard_match_snps=1),
    )
    coordinates = [(b.chromosome, b.start, b.end) for b in blocks]
    assert len(coordinates) == len(set(coordinates))
    assert sum(b.called for b in blocks) == 2
    assert sum(b.unknown for b in blocks) == len(unknown_positions)
    assert [(s.start, s.end) for s in segments] == [(1, 100000), (600001, 700000)]


def test_max_gap_must_cover_a_block(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="--max-gap must be at least --block-size"):
        segment_params(tmp_path, max_gap=99999)
    assert segment_params(tmp_path, max_gap=100000).max_gap == 100000


def test_hard_mismatch_rate_has_its_own_error(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="--hard-mismatch-rate must be at most 1"):
        segment_params(tmp_path, hard_mismatch_rate=1.1)


@needs_htslib
@pytest.mark.parametrize("min_snps,min_mb", [(41, 0.2), (4, 1.1)])
def test_segment_minimum_rejection(
    tmp_path: Path, min_snps: int, min_mb: float
) -> None:
    summary, segments, blocks = compare(
        tmp_path,
        ["0/0"] * 40,
        ["0/0"] * 40,
        min_snps=min_snps,
        min_mb=min_mb,
    )
    assert segments == []
    assert summary["segment_total_mb"] == 0
    assert all(b["state"] == "shared" for b in blocks)


@needs_htslib
def test_opposite_homozygotes_in_reverse(tmp_path: Path) -> None:
    summary, segments, blocks = compare(tmp_path, ["1/1"] * 40, ["0/0"] * 40)
    assert segments == []
    assert summary["mismatches"] == 40
    assert all(b["state"] == "unshared" for b in blocks)
    assert summary["inputs"][0]["filled"] is True
    assert summary["inputs"][0]["variants_only"] is True
    assert summary["inputs"][0]["ratio"] == pytest.approx(4 / 3)
    assert summary["inputs"][1]["filled"] is False
    assert summary["inputs"][1]["variants_only"] is False


@needs_htslib
@pytest.mark.parametrize(
    "changed_row",
    [
        "1\t10000\t.\tG\tA\t.\tPASS\t.\tGT\t0/1",
        "1\t10000\t.\tA\tC\t.\tPASS\t.\tGT\t1/1",
        "1\t10000\t.\tA\tG\t.\tPASS\t.\tGT\t0",
        "1\t10000\t.\tA\tG\t.\tLowQual\t.\tGT\t0/1",
    ],
)
def test_filled_inputs_mask_unresolved_present_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_row: str,
) -> None:
    a = write_vcf(tmp_path / "a.vcf", ["0/1"] * 40)
    b = write_vcf(tmp_path / "b.vcf", ["0/1"] * 40)
    a.write_text(
        a.read_text().replace(
            "1\t10000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            changed_row,
        )
    )
    # The other person's absent record is filled as reference. A REF
    # disagreement must mask that inferred call for this person too.
    b.write_text(
        b.read_text().replace(
            "1\t10000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
            "",
        )
    )
    monkeypatch.setattr(_relate_vcf, "record_density", lambda *_: 500.0)
    params = qc.QcSegmentsParams(
        input=a,
        input2=b,
        sites=write_vcf(tmp_path / "panel.vcf", None, af=True),
        outdir=tmp_path / "results",
        min_snps=4,
        min_mb=0.2,
        hard_match_snps=2,
    )

    def check_masked_calls(
        sites: list[_relate_vcf.Site],
        calls_a: dict[tuple[str, int], tuple[str, str]],
        calls_b: dict[tuple[str, int], tuple[str, str]],
        lengths: dict[str, int],
        settings: qc.QcSegmentsParams,
        *,
        varying_only: bool,
    ) -> tuple[list[Block], list[Segment]]:
        assert not varying_only
        assert ("1", 10000) not in calls_a
        if "\tG\tA\t" in changed_row:
            assert ("1", 10000) not in calls_b
        else:
            assert calls_b["1", 10000] == ("A", "A")
        return compare_sites(sites, calls_a, calls_b, lengths, settings)

    monkeypatch.setattr(segments_command, "compare_sites", check_masked_calls)
    assert qc.segments(params).status == "ok"
    folder = next((tmp_path / "results").glob("segments_*"))
    summary = json.loads((folder / "summary.json").read_text())
    assert all(c["filled"] for c in summary["inputs"])
    assert summary["unknown_sites"] == 1
    assert summary["half_matches"] == 0
    assert summary["full_matches"] == 39
    assert summary["panel_ref_disagreement_sites"] == int("\tG\tA\t" in changed_row)


@needs_htslib
@pytest.mark.parametrize(
    "problem",
    [
        "duplicate",
        "multi-allelic",
        "sex-contig",
        "build",
        "two-samples",
        "contig-length",
    ],
)
def test_input_and_panel_checks(tmp_path: Path, problem: str) -> None:
    a = write_vcf(tmp_path / "a.vcf", ["0/0"] * 40)
    b = write_vcf(tmp_path / "b.vcf", ["0/0"] * 40)
    panel = write_vcf(tmp_path / "panel.vcf", None)
    if problem == "duplicate":
        panel.write_text(panel.read_text() + "1\t10000\t.\tA\tG\t.\tPASS\t.\n")
    elif problem == "multi-allelic":
        panel.write_text(panel.read_text().replace("\tA\tG\t", "\tA\tG,C\t", 1))
    elif problem == "sex-contig":
        panel.write_text(
            panel.read_text().replace(
                "#CHROM", "##contig=<ID=X,length=156040895>\n#CHROM"
            )
            + "X\t10000\t.\tA\tG\t.\tPASS\t.\n"
        )
    elif problem == "build":
        b.write_text(b.read_text().replace("248956422", "249250621"))
    elif problem == "two-samples":
        b.write_text(
            b.read_text()
            .replace("\tFORMAT\tsample", "\tFORMAT\tsample\tsample2")
            .replace("\tGT\t0/0", "\tGT\t0/0\t0/0")
        )
    else:
        panel.write_text(
            panel.read_text().replace(
                "#CHROM", "##contig=<ID=2,length=242193529>\n#CHROM"
            )
            + "2\t10000\t.\tA\tG\t.\tPASS\t.\n"
        )
    message = {
        "duplicate": "unique biallelic autosomal SNPs",
        "multi-allelic": "unique biallelic autosomal SNPs",
        "sex-contig": "unique biallelic autosomal SNPs",
        "build": "same confirmed reference build",
        "two-samples": "one sample per VCF",
        "contig-length": "contig names and lengths",
    }[problem]
    with pytest.raises(CommandFailed, match=message):
        qc.segments(
            qc.QcSegmentsParams(
                input=a, input2=b, sites=panel, outdir=tmp_path / "results"
            )
        )
    assert list((tmp_path / "results").glob("segments_*")) == []


@needs_htslib
def test_chr_prefix_multiple_chromosomes_and_unused_contigs(tmp_path: Path) -> None:
    paths = [
        write_vcf(tmp_path / f"{name}.vcf", gt)
        for name, gt in [
            ("a", ["0/0"] * 40),
            ("b", ["0/0"] * 40),
            ("panel", None),
        ]
    ]
    for path in paths:
        text = (
            path.read_text().replace("ID=1,", "ID=chr1,").replace("\n1\t", "\nchr1\t")
        )
        text = text.replace("#CHROM", "##contig=<ID=chr2,length=242193529>\n#CHROM")
        row = "chr2\t10000\t.\tA\tG\t.\tPASS\t."
        path.write_text(text + row + ("\tGT\t0/0" if path != paths[-1] else "") + "\n")
    # An unused chrM or decoy does not constrain the autosomal comparison.
    paths[-1].write_text(
        paths[-1]
        .read_text()
        .replace(
            "#CHROM",
            "##contig=<ID=chrM,length=16569>\n##contig=<ID=decoy,length=1000>\n#CHROM",
        )
    )
    paths[0].write_text(
        paths[0]
        .read_text()
        .replace("#CHROM", "##contig=<ID=chrM,length=16571>\n#CHROM")
    )
    params = qc.QcSegmentsParams(
        input=paths[0],
        input2=paths[1],
        sites=paths[2],
        outdir=tmp_path / "results",
        min_snps=1,
        min_mb=0.01,
        hard_match_snps=1,
    )
    assert qc.segments(params).status == "ok"
    folder = next((tmp_path / "results").glob("segments_*"))
    with (folder / "segments.tsv").open() as source:
        segments = list(csv.DictReader(source, delimiter="\t"))
    assert [(s["chromosome"], s["start"], s["end"]) for s in segments] == [
        ("chr1", "1", "1000000"),
        ("chr2", "1", "100000"),
    ]
    summary = json.loads((folder / "summary.json").read_text())
    assert list(summary["chromosome_lengths"]) == ["chr1", "chr2"]


@needs_htslib
def test_failed_preparation_preserves_previous_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.utils import WGSExtractError

    params = qc.QcSegmentsParams(
        input=write_vcf(tmp_path / "a.vcf", ["0/0"] * 40),
        input2=write_vcf(tmp_path / "b.vcf", ["0/0"] * 40),
        sites=write_vcf(tmp_path / "panel.vcf", None),
        outdir=tmp_path / "results",
    )
    earlier = tmp_path / "results" / "segments_previous"
    earlier.mkdir(parents=True)
    sentinel = earlier / "summary.json"
    sentinel.write_text("previous result\n")

    def fail_prepare(*_args: object, command: str) -> None:
        assert command == "qc segments"
        raise WGSExtractError("preparation failed")

    monkeypatch.setattr(_relate_vcf, "prepare", fail_prepare)
    with pytest.raises(CommandFailed, match="preparation failed"):
        qc.segments(params)
    assert list((tmp_path / "results").glob("segments_*")) == [earlier]
    assert sentinel.read_text() == "previous result\n"


@needs_htslib
def test_filled_variants_only_inputs_infer_absent_reference(tmp_path: Path) -> None:
    summary, segments, _blocks = compare(
        tmp_path,
        ["absent"] + ["0/1"] * 39,
        ["0/1"] * 40,
    )
    assert all(c["filled"] and c["variants_only"] for c in summary["inputs"])
    assert summary["full_matches"] == 39
    assert summary["half_matches"] == 1
    assert summary["unknown_sites"] == 0
    assert len(segments) == 1


@pytest.mark.parametrize(
    "gap,expected", [(500000, [(1, 600000)]), (500001, [(1, 100000), (500001, 600000)])]
)
def test_max_gap_boundary(
    tmp_path: Path, gap: int, expected: list[tuple[int, int]]
) -> None:
    positions = [10010, 10010 + gap]
    sites = [_relate_vcf.Site("1", p, "A", "G", None) for p in positions]
    calls = {("1", p): ("A", "G") for p in positions}
    _blocks, segments = compare_sites(
        sites,
        calls,
        calls,
        {"1": 248956422},
        segment_params(tmp_path, min_snps=1, min_mb=0.01, hard_match_snps=1),
    )
    assert [(s.start, s.end) for s in segments] == expected


@needs_htslib
def test_segments_gvcf_refusal_names_command_and_supported_input(tmp_path: Path):
    a = write_vcf(tmp_path / "a.g.vcf", ["0/0"] * 40)
    a.write_text(a.read_text().replace("\tA\tG\t", "\tA\t<NON_REF>\t"))
    params = qc.QcSegmentsParams(
        input=a,
        input2=write_vcf(tmp_path / "b.vcf", ["0/0"] * 40),
        sites=write_vcf(tmp_path / "panel.vcf", None, af=True),
        outdir=tmp_path / "results",
    )
    with pytest.raises(CommandFailed) as error:
        qc.segments(params)
    message = str(error.value)
    assert "qc segments" in message
    assert "gVCF" in message
    assert "all-sites VCF" in message
    assert "ancestry relate" not in message
    assert "BAM" not in message and "CRAM" not in message
