"""``qc coverage --by`` (#336): per-target depth and enrichment."""

import csv
import subprocess
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.qc import targets
from wgsextract_cli.core.ref_library import ncount_table
from wgsextract_cli.core.utils import UsageError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

needs_samtools = needs_tools("samtools")


def test_pipeline_closes_pipe_when_second_launch_fails(tmp_path, monkeypatch):
    first = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE)

    def launch(command, **kwargs):
        if command[1] == "view":
            return first
        raise OSError("cannot launch depth")

    monkeypatch.setattr(targets, "popen", launch)
    with first:
        with pytest.raises(OSError, match="cannot launch depth"):
            with targets._pipeline(
                [["samtools", "view"], ["samtools", "depth"]], tmp_path
            ):
                pytest.fail("depth did not start")
        assert first.stdout.closed


_REAL_PACKAGED_TABLE = ncount_table.packaged_table
_CACHED_PACKAGED_TABLE: list[ncount_table.ReferenceNCounts] | None = None


@pytest.fixture(autouse=True)
def _cache_packaged_ncount_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parse the immutable packaged N-count TSV once per worker."""

    def _fast_packaged_table() -> list[ncount_table.ReferenceNCounts]:
        global _CACHED_PACKAGED_TABLE
        if _CACHED_PACKAGED_TABLE is None:
            _CACHED_PACKAGED_TABLE = _REAL_PACKAGED_TABLE()
        return list(_CACHED_PACKAGED_TABLE)

    monkeypatch.setattr(ncount_table, "packaged_table", _fast_packaged_table)


def _sample(tmp_path: Path) -> str:
    """chr1 depths 1..20: 1 1 3 3 3 2 2 3 1 2 2 2 1 1 2 1 0 0 0 1; chrM 50x."""
    lines = ["@SQ\tSN:chr1\tLN:20", "@SQ\tSN:chrM\tLN:10"]
    reads = [
        ("r1", 0, 1, "5M2D5M"),  # the deletion adds no depth
        ("r2", 99, 3, "6M"),
        ("r2", 147, 3, "6M"),  # overlapping mates both count
        ("r3", 1024, 1, "4M"),  # duplicates don't
        ("r4", 0, 10, "3M2I3M"),
        ("r5", 0, 15, "2M3N2M"),
    ]
    for name, flag, pos, cigar in reads:
        length = sum(int(n) for n, op in _ops(cigar) if op in "MI")
        lines.append(
            f"{name}\t{flag}\tchr1\t{pos}\t60\t{cigar}\t*\t0\t0\t{'A' * length}\t{'I' * length}"
        )
    lines += [
        f"m{i}\t0\tchrM\t1\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII" for i in range(50)
    ]
    return sam_to_bam(lines, tmp_path / "s.bam")


def _ops(cigar: str):
    import re

    return re.findall(r"(\d+)([MIDNS])", cigar)


def _coverage(
    tmp_path: Path, bed: str, form: str = "bam", **fields
) -> tuple[api.Result, list[dict]]:
    path = tmp_path / "panel.bed"
    path.write_text(bed, encoding="utf-8")
    sample = Path(_sample(tmp_path))
    if form == "unindexed":
        Path(f"{sample}.bai").unlink()
    elif form == "cram":
        ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 20, "chrM": "A" * 10})
        cram = sample.with_suffix(".cram")
        run_command(
            ["samtools", "view", "-C", "-T", ref, "-o", cram, "--write-index", sample]
        )
        sample, fields = cram, {**fields, "ref": ref}
    result = api.qc.coverage(
        api.QcCoverageParams(input=sample, by=path, outdir=tmp_path / "o", **fields)
    )
    (table,) = [o for o in result.outputs if o.role == "target_coverage"]
    with open(table.path, encoding="utf-8", newline="") as stream:
        return result, list(csv.DictReader(stream, delimiter="\t"))


@needs_samtools
@pytest.mark.parametrize("form", ["bam", "unindexed", "cram"])
def test_per_target_depth_enrichment_and_low_targets(tmp_path, form):
    result, rows = _coverage(
        tmp_path,
        "track name=panel\nchr1\t2\t8\tA\nchr1\t5\t12\tB\n1\t15\t20\n",
        form,
        min_depth=2,
    )
    by_name = {r["Name"]: r for r in rows}
    # A: depths 3 3 3 2 2 3; B: 2 2 3 1 2 2 2; 1:16-20: 1 0 0 0 1.
    assert by_name["A"]["Mean depth"] == "2.67"
    assert by_name["A"]["Median depth"] == "3.0"
    assert (by_name["B"]["Mean depth"], by_name["B"]["Fraction >=min"]) == (
        "2.00",
        "0.8571",
    )
    unnamed = by_name["1:16-20"]
    assert (unnamed["Contig"], unnamed["Median depth"], unnamed["Low"]) == (
        "chr1",
        "0.0",
        "true",
    )
    metrics = result.metrics
    # On target (merged 3-12, 16-20): 25 depth over 15 bases; off target
    # (1-2, 13-15): 6 over 5. chrM's 50x is left out.
    assert metrics["on_target_mean_depth"] == pytest.approx(25 / 15, abs=1e-3)
    assert metrics["off_target_mean_depth"] == pytest.approx(6 / 5)
    assert metrics["enrichment"] == pytest.approx((25 / 15) / (6 / 5), abs=0.01)
    assert metrics["targets_below_min_depth"] == 1
    assert [w.code for w in result.warnings] == ["targets_below_min_depth"]
    summary = next(o for o in result.outputs if o.role == "target_summary")
    assert "Enrichment (on/off-target mean): 1.4x" in Path(summary.path).read_text(
        encoding="utf-8"
    )


@needs_samtools
def test_overlapping_targets_count_once_in_the_covered_fraction(tmp_path):
    # Union chr1:3-8 has depths 3 3 3 2 2 3: four of six bases reach 3x.
    result, _ = _coverage(tmp_path, "chr1\t2\t8\tA\nchr1\t2\t5\tB\n", min_depth=3)
    assert result.metrics["fraction_at_min_depth"] == pytest.approx(4 / 6, abs=1e-5)


@needs_samtools
def test_whole_contig_targets_have_no_off_target(tmp_path):
    result, rows = _coverage(tmp_path, "chr1\t0\t20\tall\nchrM\t0\t10\tmt\n")
    assert [r["Mean depth"] for r in rows] == ["1.55", "50.00"]
    assert result.metrics["off_target_mean_depth"] == 0
    assert result.metrics["enrichment"] is None


@needs_samtools
@pytest.mark.parametrize(
    ("bed", "message"),
    [
        ("chr9\t0\t5\n", "contigs the alignment lacks: chr9"),
        ("chr1\t0\t25\n", "beyond the end of chr1"),
        ("chr1\tx\t5\n", "is not BED"),
    ],
)
def test_bad_bed_is_refused(tmp_path, bed, message):
    with pytest.raises(api.CommandFailed, match=message):
        _coverage(tmp_path, bed)


def test_by_excludes_bins(tmp_path):
    with pytest.raises(UsageError, match="--by can't be combined"):
        api.QcCoverageParams(input=tmp_path / "x.bam", by=tmp_path / "p.bed", bins=True)


@needs_samtools
@pytest.mark.parametrize("region", [None, "chr20", "chr20:1-10", "20", "20:1-10"])
def test_bug_861_regional_bam_denominators_retain_full_header(tmp_path, region):
    # chr1 remains in the header, without reads: never infer assay scope from it.
    sample = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:1000",
            "@SQ\tSN:chr20\tLN:20",
            "r1\t0\tchr20\t1\t60\t20M\t*\t0\t0\t" + "A" * 20 + "\t" + "I" * 20,
            "r2\t0\tchr20\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII",
        ],
        tmp_path / "regional.bam",
    )
    bed = tmp_path / "panel.bed"
    bed.write_text("chr20\t0\t5\tA\nchr20\t2\t5\tB\n", encoding="utf-8", newline="\n")
    result = api.qc.coverage(
        api.QcCoverageParams(
            input=Path(sample),
            by=bed,
            region=region,
            outdir=tmp_path / "out",
            min_depth=1,
        )
    )
    off_bases, off_depth = {
        None: (1015, 15),
        "chr20": (15, 15),
        "chr20:1-10": (5, 5),
        "20": (15, 15),
        "20:1-10": (5, 5),
    }[region]
    assert result.metrics["target_bases"] == 5
    assert result.metrics["off_target_bases"] == off_bases
    assert result.metrics["on_target_mean_depth"] == 2
    assert result.metrics["off_target_mean_depth"] == pytest.approx(
        off_depth / off_bases, abs=0.001
    )
    assert result.metrics["enrichment"] == pytest.approx(
        2 / (off_depth / off_bases), abs=0.01
    )
    assert result.metrics["assessed_scope"] == (region or "whole alignment header")
    assert result.provenance.params["region"] == region
    summary = next(o for o in result.outputs if o.role == "target_summary")
    assert f"Assessed scope: {region or 'whole alignment header'}" in Path(
        summary.path
    ).read_text(encoding="utf-8")


@needs_samtools
@pytest.mark.parametrize("region", ["chr9", "chr1:0-10", "chr1:1-21", "chr1:6-10"])
def test_bug_861_invalid_or_outside_target_scope_is_refused(tmp_path, region):
    with pytest.raises(api.CommandFailed, match="--region"):
        _coverage(tmp_path, "chr1\t2\t8\tA\n", region=region)


@needs_samtools
def test_bug_861_invalid_scope_explains_interval_syntax(tmp_path):
    with pytest.raises(api.CommandFailed, match="1-based inclusive"):
        _coverage(tmp_path, "chr1\t2\t8\tA\n", region="chr1:invalid")
