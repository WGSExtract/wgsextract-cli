"""Tests for Stage 4 of #2324: ``wgsextract consensus compare`` (dFASTA-vs-dFASTA & dFASTA-vs-microarray)."""

from __future__ import annotations

from contextvars import Context
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from wgsextract_cli import api
from wgsextract_cli.api._specs.consensus import ConsensusCompareParams
from wgsextract_cli.core.utils import run_command


@pytest.fixture
def compare(packaged_templates: Context):
    def run(params: ConsensusCompareParams, **kwargs: object):
        return packaged_templates.copy().run(api.consensus.compare, params, **kwargs)

    return run


def _bgzip_faidx(plain: Path, gz: Path) -> Path:
    with gz.open("wb") as out_f:
        run_command(["bgzip", "-c", str(plain)], stdout=out_f)
    run_command(["samtools", "faidx", str(gz)], capture_output=True)
    return gz


@needs_htslib
def test_raw_compare_dfasta_vs_dfasta_indexed_region_and_insertions(
    tmp_path: Path,
) -> None:
    # 10-bp chr1:
    # pos 1: A vs A (exact)
    # pos 2: C vs Y (C/C vs C/T -> partial_match)
    # pos 3: G vs T (G/G vs T/T -> mismatch)
    # pos 4: A vs B (A/A vs A/- -> partial_match)
    # pos 5: - vs T (-/- vs T/T -> mismatch)
    # pos 6: N vs A (only_file2_called)
    # pos 7: G vs N (only_file1_called)
    # pos 8: N vs N (both_unread)
    # pos 9: c (+GG) vs c (+GG) (exact base + matching insertion)
    # pos 10: a (+TT) vs a (+AA) (exact base + discordant insertion)
    p1 = tmp_path / "a.dfna"
    p1.write_text(
        ">chr1 [LN=10] [name=Alice] [reference=hs38] [format=wgse-diploid-fasta/1]\n"
        "ACGA-NGNca\n"
        ">chr1_9 [LN=2] [anchor=chr1:9]\n"
        "GG\n"
        ">chr1_10 [LN=2] [anchor=chr1:10]\n"
        "TT\n",
        encoding="utf-8",
        newline="\n",
    )
    p2 = tmp_path / "b.dfna"
    p2.write_text(
        ">chr1 [LN=10] [name=Bob] [reference=hs38] [format=wgse-diploid-fasta/1]\n"
        "AYTBTANNca\n"
        ">chr1_9 [LN=2] [anchor=chr1:9]\n"
        "GG\n"
        ">chr1_10 [LN=2] [anchor=chr1:10]\n"
        "AA\n",
        encoding="utf-8",
        newline="\n",
    )
    f1 = _bgzip_faidx(p1, tmp_path / "a.dfna.gz")
    f2 = _bgzip_faidx(p2, tmp_path / "b.dfna.gz")

    outdir = tmp_path / "cmp_out"
    res = api.consensus.compare(
        ConsensusCompareParams(input=f1, input2=f2, outdir=outdir)
    )
    assert res.exit_code == 0
    assert res.details["mode"] == "dfasta_vs_dfasta"
    totals = res.details["totals"]
    assert totals["sites_evaluated"] == 10
    assert totals["both_called"] == 7
    assert totals["both_unread"] == 1
    assert totals["only_file1_called"] == 1
    assert totals["only_file2_called"] == 1
    assert totals["exact_matches"] == 3  # pos 1, 9, 10
    assert totals["partial_matches"] == 2  # pos 2, 4
    assert totals["mismatches"] == 2  # pos 3, 5
    assert totals["insertion_matches"] == 1  # pos 9
    assert totals["insertion_mismatches"] == 1  # pos 10

    tsv = outdir / "a_vs_b_mismatches.tsv"
    html_report = outdir / "a_vs_b_compare.html"
    assert tsv.is_file()
    assert html_report.is_file()
    rows = tsv.read_text(encoding="utf-8").splitlines()
    # Header + 4 base discordances (pos 2,3,4,5) + 1 insertion discordance (pos 10)
    assert len(rows) == 6
    assert any("insertion_mismatch" in r and "\t10\t" in r for r in rows)

    # Regional slice chr1:1-5.
    reg_out = tmp_path / "reg_out"
    reg = api.consensus.compare(
        ConsensusCompareParams(
            input=f1, input2=f2, region="chr1:1-5", outdir=reg_out, html=False
        )
    )
    assert reg.exit_code == 0
    assert reg.details["totals"]["sites_evaluated"] == 5
    assert reg.details["totals"]["exact_matches"] == 1
    assert not (reg_out / "a_vs_b_compare.html").exists()

    # Unindexed plain .dfna comparison matches indexed totals.
    plain_out = tmp_path / "plain_out"
    plain_res = api.consensus.compare(
        ConsensusCompareParams(input=p1, input2=p2, outdir=plain_out, html=False)
    )
    assert plain_res.exit_code == 0
    assert plain_res.details["totals"] == totals


@needs_htslib
def test_raw_compare_dfasta_vs_microarray_both_orders(tmp_path: Path, compare) -> None:
    p = tmp_path / "sample.dfna"
    p.write_text(
        ">chr1 [LN=10] [name=Alice] [reference=hg19] [format=wgse-diploid-fasta/1]\n"
        "ARYG-cNTAC\n"
        ">chrM [LN=5]\n"
        "GATCA\n"
        ">chr1_6 [LN=2] [anchor=chr1:6]\n"
        "GG\n",
        encoding="utf-8",
        newline="\n",
    )
    dfna = _bgzip_faidx(p, tmp_path / "sample.dfna.gz")

    # Consumer 23andMe RAW file on GRCh37 (build 37):
    # pos 1: AA vs A (exact)
    # pos 2: AG vs R (exact)
    # pos 3: CC vs Y (C/T -> partial_match)
    # pos 4: TT vs G (mismatch)
    # pos 5: AA vs - (non-SNV deletion skipped)
    # pos 6: CC vs c (lowercase insertion anchor -> non-SNV skipped)
    # pos 7: AA vs N (only chip called)
    # pos 8: -- vs T (only dfna called)
    # chrM pos 1: G (haploid) vs G (exact)
    chip = tmp_path / "23andme_alice.txt"
    chip.write_text(
        "# This data file generated by 23andMe\n"
        "# build 37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t1\tAA\n"
        "rs2\t1\t2\tAG\n"
        "rs3\t1\t3\tCC\n"
        "rs4\t1\t4\tTT\n"
        "rs5\t1\t5\tAA\n"
        "rs6\t1\t6\tCC\n"
        "rs7\t1\t7\tAA\n"
        "rs8\t1\t8\t--\n"
        "rsM1\tMT\t1\tG\n",
        encoding="utf-8",
        newline="\n",
    )

    out1 = tmp_path / "order1"
    r1 = api.consensus.compare(
        ConsensusCompareParams(input=dfna, input2=chip, outdir=out1)
    )
    assert r1.exit_code == 0
    assert r1.details["mode"] == "dfasta_vs_microarray"
    assert r1.details["build_mismatch"] is False
    t1 = r1.details["totals"]
    assert t1["sites_evaluated"] == 9
    assert t1["non_snv_skipped"] == 2  # pos 5 del, pos 6 ins
    assert t1["both_called"] == 5  # pos 1, 2, 3, 4, MT:1
    assert t1["exact_matches"] == 3  # pos 1, 2, MT:1
    assert t1["partial_matches"] == 1  # pos 3
    assert t1["mismatches"] == 1  # pos 4
    assert t1["only_file1_called"] == 1  # pos 8 (dfna called, chip --)
    assert t1["only_file2_called"] == 1  # pos 7 (chip called, dfna N)

    # Reverse argument order: microarray first, dFASTA second.
    out2 = tmp_path / "order2"
    r2 = compare(
        ConsensusCompareParams(input=chip, input2=dfna, outdir=out2, html=False)
    )
    assert r2.exit_code == 0
    t2 = r2.details["totals"]
    assert t2["exact_matches"] == t1["exact_matches"]
    assert t2["partial_matches"] == t1["partial_matches"]
    assert t2["mismatches"] == t1["mismatches"]
    assert t2["only_file1_called"] == t1["only_file2_called"]
    assert t2["only_file2_called"] == t1["only_file1_called"]


def test_raw_compare_rejects_two_non_dfasta_files(tmp_path: Path) -> None:
    c1 = tmp_path / "c1.txt"
    c2 = tmp_path / "c2.txt"
    c1.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1\tAA\n", encoding="utf-8"
    )
    c2.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1\tAA\n", encoding="utf-8"
    )
    res = api.consensus.compare(
        ConsensusCompareParams(input=c1, input2=c2), check=False
    )
    assert res.exit_code != 0
    assert res.error is not None
    assert "microarray compare" in res.error.message


@needs_htslib
def test_raw_compare_review_regressions(tmp_path: Path, compare) -> None:
    """Cover T/U equivalence, insertion allele decoding, mixed --region, PAR/hg18, and default outdir."""
    # 1. T vs U exact match, [alleles=AT,GC] vs RY equivalence, missing insertion contig not counted as match.
    p1 = tmp_path / "f1.dfna"
    p1.write_text(
        ">chr1 [LN=5] [name=S1] [reference=hg19] [format=wgse-diploid-fasta/1]\n"
        "TcaAA\n"
        ">chr1_2 [LN=2] [anchor=chr1:2] [alleles=AT,GC]\n"
        "RY\n",
        encoding="utf-8",
        newline="\n",
    )
    p2 = tmp_path / "f2.dfna"
    p2.write_text(
        ">chr1 [LN=5] [name=S2] [reference=hg19] [format=wgse-diploid-fasta/1]\n"
        "UcaAA\n"
        ">chr1_2 [LN=2] [anchor=chr1:2] [alleles=AT,GC]\n"
        "RY\n",
        encoding="utf-8",
        newline="\n",
    )
    # 2. Mixed indexed + unindexed --region.
    f1 = _bgzip_faidx(p1, tmp_path / "f1.dfna.gz")
    out_mixed = tmp_path / "mixed_out"
    res_mixed = api.consensus.compare(
        ConsensusCompareParams(
            input=f1, input2=p2, region="chr1:1-3", outdir=out_mixed, html=False
        )
    )
    assert res_mixed.exit_code == 0
    tm = res_mixed.details["totals"]
    assert tm["exact_matches"] == 3  # T==U, c==c, a==a
    assert tm["mismatches"] == 0
    assert (
        tm["insertion_matches"] == 1
    )  # pos 2 only; missing pos 3 ins contig not counted!

    # 3. ConsensusCompareParams default outdir -> WGSEv6/ beside --input + implied_paths.
    default_params = ConsensusCompareParams(input=f1, input2=p2, html=False)
    assert default_params.output_folder() == f1.parent / "WGSEv6"
    assert ("outdir", f1.parent / "WGSEv6") in list(default_params.implied_paths())
    res_default = api.consensus.compare(default_params)
    assert res_default.exit_code == 0
    assert (f1.parent / "WGSEv6" / "f1_vs_f2_mismatches.tsv").is_file()

    # 4. Microarray: PAR/indel/hg18 build mismatch, unknown --region error, zero-overlap contig omitted.
    chip = tmp_path / "chip_b36.txt"
    chip.write_text(
        "# build 36\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rsX\tPAR1\t10\tAA\n"
        "rsInd\t1\t1\tII\n"
        "rs1\t1\t1\tTT\n"
        "rsMiss\t9\t1\tAA\n",
        encoding="utf-8",
        newline="\n",
    )
    bad_reg = compare(
        ConsensusCompareParams(
            input=f1, input2=chip, region="chr99:1-5", outdir=tmp_path / "bad"
        ),
        check=False,
    )
    assert bad_reg.exit_code != 0

    chip_out = tmp_path / "chip_out"
    res_chip = compare(
        ConsensusCompareParams(input=f1, input2=chip, outdir=chip_out, html=False)
    )
    assert res_chip.exit_code == 0
    assert res_chip.details["build_mismatch"] is True
    contig_names = [c["name"] for c in res_chip.details["contigs"]]
    assert "9" not in contig_names  # no 0-site bogus contig row
    assert res_chip.details["totals"]["non_snv_skipped"] == 1
    assert res_chip.details["totals"]["exact_matches"] == 1  # chr1:1 T vs TT
