"""Tests for Stage 4 of #2324: ``wgsextract consensus compare`` (cFASTA-vs-cFASTA & cFASTA-vs-microarray)."""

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
from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_pair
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


def test_shared_segments_are_clipped_before_the_cm_cutoff(tmp_path: Path) -> None:
    a, b = tmp_path / "a.cfa", tmp_path / "b.cfa"
    for path in (a, b):
        path.write_text(
            ">chr1 [format=wgse-consensus-fasta/1]\n" + "A" * 100_000 + "\n",
            encoding="ascii",
        )
    region = "chr1:9999-10002"
    filtered = compare_cfasta_pair(a, b, region=region, min_cm=0.02).segment_match
    assert filtered is not None
    assert not filtered.segments
    unfiltered = compare_cfasta_pair(
        a, b, region=region, min_cm=0, min_snps=1
    ).segment_match
    assert unfiltered is not None
    (segment,) = unfiltered.segments
    assert (segment.start_bp, segment.end_bp, segment.length_bp) == (9999, 10002, 4)


@needs_htslib
def test_raw_compare_cfasta_vs_cfasta_indexed_region_and_insertions(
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
    p1 = tmp_path / "a.cfa"
    p1.write_text(
        ">chr1 [LN=10] [name=Alice] [reference=hs38] [format=wgse-consensus-fasta/1]\n"
        "ACGA-NGNca\n"
        ">chr1_9 [LN=2] [anchor=chr1:9]\n"
        "GG\n"
        ">chr1_10 [LN=2] [anchor=chr1:10]\n"
        "TT\n",
        encoding="utf-8",
        newline="\n",
    )
    p2 = tmp_path / "b.cfa"
    p2.write_text(
        ">chr1 [LN=10] [name=Bob] [reference=hs38] [format=wgse-consensus-fasta/1]\n"
        "AYTBTANNca\n"
        ">chr1_9 [LN=2] [anchor=chr1:9]\n"
        "GG\n"
        ">chr1_10 [LN=2] [anchor=chr1:10]\n"
        "AA\n",
        encoding="utf-8",
        newline="\n",
    )
    f1 = _bgzip_faidx(p1, tmp_path / "a.cfa.gz")
    f2 = _bgzip_faidx(p2, tmp_path / "b.cfa.gz")

    outdir = tmp_path / "cmp_out"
    res = api.consensus.compare(
        ConsensusCompareParams(input=f1, input2=f2, outdir=outdir)
    )
    assert res.exit_code == 0
    assert res.details["mode"] == "cfasta_vs_cfasta"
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

    # Unindexed plain .cfa comparison matches indexed totals.
    plain_out = tmp_path / "plain_out"
    plain_res = api.consensus.compare(
        ConsensusCompareParams(input=p1, input2=p2, outdir=plain_out, html=False)
    )
    assert plain_res.exit_code == 0
    assert plain_res.details["totals"] == totals


@needs_htslib
def test_raw_compare_cfasta_vs_microarray_both_orders(tmp_path: Path, compare) -> None:
    p = tmp_path / "sample.cfa"
    p.write_text(
        ">chr1 [LN=10] [name=Alice] [reference=hg19] [format=wgse-consensus-fasta/1]\n"
        "ARYG-cNTAC\n"
        ">chrM [LN=5]\n"
        "GATCA\n"
        ">chr1_6 [LN=2] [anchor=chr1:6]\n"
        "GG\n",
        encoding="utf-8",
        newline="\n",
    )
    cfa = _bgzip_faidx(p, tmp_path / "sample.cfa.gz")

    # Consumer 23andMe RAW file on GRCh37 (build 37):
    # pos 1: AA vs A (exact)
    # pos 2: AG vs R (exact)
    # pos 3: CC vs Y (C/T -> partial_match)
    # pos 4: TT vs G (mismatch)
    # pos 5: AA vs - (non-SNV deletion skipped)
    # pos 6: CC vs c (lowercase insertion anchor -> non-SNV skipped)
    # pos 7: AA vs N (only chip called)
    # pos 8: -- vs T (only cfa called)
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
    r1 = compare(ConsensusCompareParams(input=cfa, input2=chip, outdir=out1))
    assert r1.exit_code == 0
    assert r1.metrics["mode"] == "microarray_vs_microarray"
    assert r1.details["build_mismatch"] is False
    assert r1.details["comparable_snps"] == 5  # pos 1, 2, 3, 4, MT:1
    assert r1.details["exact_matches"] == 3  # pos 1, 2, MT:1
    assert r1.details["partial_matches"] == 1  # pos 3
    assert r1.details["mismatches"] == 1  # pos 4
    assert r1.details["file1"]["file"] == cfa.name
    assert r1.details["file2"]["file"] == chip.name

    # Reverse argument order: microarray first, cFASTA second.
    out2 = tmp_path / "order2"
    r2 = compare(
        ConsensusCompareParams(input=chip, input2=cfa, outdir=out2, html=False)
    )
    assert r2.exit_code == 0
    assert r2.details["exact_matches"] == r1.details["exact_matches"]
    assert r2.details["partial_matches"] == r1.details["partial_matches"]
    assert r2.details["mismatches"] == r1.details["mismatches"]
    assert r2.details["file1"]["file"] == chip.name
    assert r2.details["file2"]["file"] == cfa.name


def test_raw_compare_accepts_two_microarray_files(tmp_path: Path, compare) -> None:
    c1 = tmp_path / "c1.txt"
    c2 = tmp_path / "c2.txt"
    c1.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\nrs2\t1\t200\tAG\n",
        encoding="utf-8",
    )
    c2.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\nrs2\t1\t200\tGG\n",
        encoding="utf-8",
    )
    res = compare(
        ConsensusCompareParams(input=c1, input2=c2, outdir=tmp_path / "out", html=False)
    )
    assert res.exit_code == 0
    assert res.metrics["mode"] == "microarray_vs_microarray"
    assert res.details["exact_matches"] == 1
    assert res.details["partial_matches"] == 1
    assert res.details["mismatches"] == 0


@needs_htslib
def test_raw_compare_review_regressions(tmp_path: Path, compare) -> None:
    """Cover T/U equivalence, insertion allele decoding, mixed --region, PAR/hg18, and default outdir."""
    # 1. T vs U exact match, [alleles=AT,GC] vs RY equivalence, missing insertion contig not counted as match.
    p1 = tmp_path / "f1.cfa"
    p1.write_text(
        ">chr1 [LN=5] [name=S1] [reference=hg19] [format=wgse-consensus-fasta/1]\n"
        "TcaAA\n"
        ">chr1_2 [LN=2] [anchor=chr1:2] [alleles=AT,GC]\n"
        "RY\n",
        encoding="utf-8",
        newline="\n",
    )
    p2 = tmp_path / "f2.cfa"
    p2.write_text(
        ">chr1 [LN=5] [name=S2] [reference=hg19] [format=wgse-consensus-fasta/1]\n"
        "UcaAA\n"
        ">chr1_2 [LN=2] [anchor=chr1:2] [alleles=AT,GC]\n"
        "RY\n",
        encoding="utf-8",
        newline="\n",
    )
    # 2. Mixed indexed + unindexed --region.
    f1 = _bgzip_faidx(p1, tmp_path / "f1.cfa.gz")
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
    assert (f1.parent / "WGSEv6" / "reports" / "f1_vs_f2_mismatches.tsv").is_file()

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

    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files
    from wgsextract_cli.core.utils import WGSExtractError

    empty_ref = tmp_path / "empty_ref"
    empty_ref.mkdir()
    with pytest.raises(WGSExtractError, match="lifting over"):
        compare_cfasta_files(f1, chip, reflib=empty_ref)


def test_bfa_binary_encoding_equals_anchor_and_segment_matching(tmp_path: Path) -> None:
    """Verify 8-bit .bfa roundtrip, '=' lowercase delete anchor, and >=1 cM segment matching."""
    from wgsextract_cli.core.raw.bfa import (
        BFA_DEL,
        BFA_DEL_INS,
        BfaWriter,
        decode_bfa_to_ascii,
        decode_bfa_to_char,
        encode_ascii_to_bfa,
        encode_char_to_bfa,
    )
    from wgsextract_cli.core.raw.consensus_codes import (
        decode_consensus_base,
        has_insertion_flag,
        strip_insertion_flag,
        to_insertion_anchor,
    )
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader

    # 1. '=' is lowercase '-'
    assert has_insertion_flag("=")
    assert not has_insertion_flag("-")
    assert to_insertion_anchor("-") == "="
    assert strip_insertion_flag("=") == "-"
    assert decode_consensus_base("=") == ("-", "-")
    assert encode_char_to_bfa("-") == BFA_DEL == 0x30
    assert encode_char_to_bfa("=") == BFA_DEL_INS == 0xB0
    assert decode_bfa_to_char(BFA_DEL_INS) == "="

    # 2. All cFASTA codes roundtrip losslessly through 8-bit .bfa
    all_codes = "ACGTRYSWKMBDHV-NILEacgtryswkmbdhv=nile"
    encoded = encode_ascii_to_bfa(all_codes)
    assert decode_bfa_to_ascii(encoded).decode("ascii") == all_codes

    # 3. Write two 2.5 Mb .bfa files sharing a 1.5 Mb (~1.8 cM) Full-Match (IBD2) segment
    #    followed by an IBS0 mismatch region, and verify >= 1 cM segment detection, CSV, and graphic.
    seg_len = 1_500_000
    diff_len = 1_000_000
    s1 = ("A" * seg_len) + ("A" * diff_len)
    s2 = ("A" * seg_len) + ("G" * diff_len)

    bfa1 = tmp_path / "p1.bfa"
    bfa2 = tmp_path / "p2.bfa"
    with bfa1.open("wb") as fh1, BfaWriter(fh1) as w1:
        w1.write_contig_ascii(
            f">chr1 [LN={len(s1)}] [name=P1] [reference=hg38] [format=wgse-consensus-fasta/1]",
            s1,
        )
    with bfa2.open("wb") as fh2, BfaWriter(fh2) as w2:
        w2.write_contig_ascii(
            f">chr1 [LN={len(s2)}] [name=P2] [reference=hg38] [format=wgse-consensus-fasta/1]",
            s2,
        )

    with ConsensusFastaReader(bfa1) as r:
        assert r.is_binary is True
        assert r.indexed is True
        assert r.fetch_raw_slice(r.main_contigs["chr1"], 0, 10) == "AAAAAAAAAA"

    out_dir = tmp_path / "seg_out"
    res = api.consensus.compare(
        ConsensusCompareParams(input=bfa1, input2=bfa2, outdir=out_dir, min_cm=1.0)
    )
    assert res.exit_code == 0
    sm = res.details["segment_match"]
    assert sm["segment_count"] == 1
    assert sm["total_shared_cm"] >= 1.5
    assert sm["full_match_cm"] >= 1.5
    assert sm["segments"][0]["match_type"] == "full"

    csv_path = out_dir / "p1_vs_p2_segments.csv"
    assert csv_path.is_file()
    csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert csv_lines[0].startswith(
        "build,chrom,start_bp,end_bp,length_bp,start_cm,end_cm,length_cm,match_type"
    )
    assert csv_lines[1].startswith("Build 38,")
    assert len(csv_lines) == 2

    html_path = out_dir / "p1_vs_p2_compare.html"
    assert html_path.is_file()
    html_text = html_path.read_text(encoding="utf-8")
    assert "Shared DNA Segments (GEDMatch-style)" in html_text
    assert "p1_vs_p2_segments.csv" in html_text
    assert "Full Match (IBD2 / FIR)" in html_text


def test_bfa_indel_mismatch_display_preserves_ibs(tmp_path):
    from wgsextract_cli.core.raw.bfa import BfaWriter

    paths = [tmp_path / "a.bfa", tmp_path / "b.bfa"]
    for path, code in zip(paths, ("I", "E"), strict=True):
        with path.open("wb") as stream, BfaWriter(stream) as writer:
            writer.write_contig_ascii(">1 [format=wgse-consensus-fasta/1]", code)
    summary = compare_cfasta_pair(*paths, max_mismatches=1)
    assert summary.totals.mismatches == 1
    assert summary.mismatches[0].file1_call == "I (I/I)"
    assert summary.mismatches[0].file2_call == "E (D/D)"


@pytest.mark.parametrize("limit", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
def test_raw_mismatch_limit_preserves_totals(tmp_path, compare, limit, mixed):
    paths = [tmp_path / "a.txt", tmp_path / "b.txt"]
    for path, gt in zip(paths, ("AA", "GG"), strict=True):
        path.write_text(f"# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1\t{gt}\n")
    if mixed:
        paths[0] = tmp_path / "a.cfa"
        paths[0].write_text(">1 [format=wgse-consensus-fasta/1]\nA\n")
    result = compare(
        ConsensusCompareParams(
            input=paths[0],
            input2=paths[1],
            outdir=tmp_path / "out",
            max_mismatches=limit,
            html=False,
        )
    )
    assert result.details["mismatches"] == 1
    assert result.details["mismatches_count"] == 1
    assert result.details["mismatches_truncated"] is (limit == 0)
    assert result.details["mismatches_inline"] is (limit == 1)
    from wgsextract_cli.core.microarray.raw_compare_render import (
        render_raw_compare_body_html,
        render_raw_compare_text,
    )
    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files

    summary = compare_cfasta_files(*paths, max_mismatches=limit)
    text = render_raw_compare_text(summary)
    html = render_raw_compare_body_html(summary)
    assert "None (0 mismatched SNPs)" not in text
    assert "No mismatched SNPs" not in html
    assert "Mismatched SNPs (1)" in html
    if limit == 0:
        assert "1 mismatched SNPs; report limited to 0 rows" in text
        assert "1 mismatched SNPs; report limited to 0 rows" in html
        assert "Full mismatches table" not in text and "Full table" not in html
    mismatch = next(
        Path(output.path)
        for output in result.outputs
        if output.role == "raw_compare_mismatches"
    )
    assert len(mismatch.read_text().splitlines()) == 1 + limit


@needs_htslib
def test_indexed_indel_projection_matches_streaming(tmp_path):
    from wgsextract_cli.core.microarray.raw_parse import parse_raw_file
    from wgsextract_cli.core.raw.cfasta_compare_microarray import (
        cfasta_to_microarray_raw,
    )

    source = tmp_path / "calls.cfa"
    source.write_text(">1 [format=wgse-consensus-fasta/1]\nIEL\n")
    chip = tmp_path / "chip.txt"
    chip.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1\tII\nrs2\t1\t2\tDD\nrs3\t1\t3\tDI\n"
    )
    parsed = parse_raw_file(chip)
    plain = tmp_path / "plain.txt"
    indexed = tmp_path / "indexed.txt"
    cfasta_to_microarray_raw(source, parsed, plain)
    run_command(["samtools", "faidx", str(source)])
    cfasta_to_microarray_raw(source, parsed, indexed)
    assert indexed.read_bytes() == plain.read_bytes()
    assert "rs1\t1\t1\tII" in indexed.read_text()


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_raw_mismatch_reports_keep_mixed_indel_total(tmp_path, limit):
    import json

    from wgsextract_cli.core.microarray.raw_compare_render import (
        render_raw_compare_body_html,
        render_raw_compare_text,
    )
    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files

    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    header = "# rsid\tchromosome\tposition\tgenotype\n"
    first.write_text(header + "rs1\t1\t1\tAA\nrs2\t1\t2\tII\nrs3\t1\t3\tAA\n")
    second.write_text(header + "rs1\t1\t1\tGG\nrs2\t1\t2\tAA\nrs3\t1\t3\tAA\n")
    summary = compare_cfasta_files(
        first, second, max_mismatches=limit
    ).with_mismatches_file("mismatches.tsv")
    details = json.loads(json.dumps(summary.to_dict()))
    assert (
        details["mismatches"],
        details["mixed_indels"],
        details["mismatches_count"],
    ) == (1, 1, 2)
    assert details["mismatches_truncated"] is (limit < 2)
    assert details["mismatches_inline"] is (limit >= 2)
    assert len(summary.mismatch_records) == min(limit, 2)
    text, html = render_raw_compare_text(summary), render_raw_compare_body_html(summary)
    assert "Mismatched SNPs (2)" in html
    if limit < 2:
        note = f"2 mismatched SNPs; report limited to {limit} rows."
        assert note in text and note in html
        assert "Full mismatches table" not in text and "Full table" not in html
    else:
        assert "Full mismatches table saved to: mismatches.tsv" in text
        assert "Full table also written to" in html


@pytest.mark.parametrize("damage", ["nonnumeric", "truncated"])
def test_3161_bad_optional_map_falls_back(tmp_path, damage):
    import gzip

    from wgsextract_cli.core.raw.segment_match import GeneticMapConverter

    path = tmp_path / "imputation/1kGP-30x-GRCh38/chr1/map.gmap.gz"
    path.parent.mkdir(parents=True)
    body = b"1 0 0\n100 0 1\n"
    if damage == "nonnumeric":
        body += b"bad 0 2\n"
    compressed = gzip.compress(body, mtime=0)
    path.write_bytes(compressed[:-4] if damage == "truncated" else compressed)
    converter = GeneticMapConverter(build="hg38", reflib=tmp_path)
    fallback = GeneticMapConverter(build="hg38")
    assert converter.bp_to_cm("chr1", 100, 1000) == fallback.bp_to_cm("chr1", 100, 1000)
    assert not converter.used_genetic_map
    assert converter._gmap_cache["1"] is None


def test_raw_vs_raw_segment_matching_and_karyogram(tmp_path, compare):
    from wgsextract_cli.core.microarray.raw_compare_render import (
        render_raw_compare_body_html,
        render_raw_compare_html,
        render_raw_compare_text,
    )
    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files

    # Build two GRCh38 RAW files:
    # - chr1: 50 markers across 1..25 Mb with identical genotypes (IBD2 / full match)
    #   plus one isolated genotyping error after 35 clean markers (should bridge).
    # - chr2: 40 markers across 1..20 Mb with half-identical genotypes (IBD1 / half match).
    # - chr3: 40 markers across 1..20 Mb with alternating opposite homozygotes (no match).
    header = "# build 38\n# rsid\tchromosome\tposition\tgenotype\n"
    rows1: list[str] = []
    rows2: list[str] = []
    for i in range(65):
        pos = 1_000_000 + i * 400_000
        g1 = "AA" if i % 2 == 0 else "AG"
        g2 = "GG" if i == 52 else g1
        rows1.append(f"rs1_{i}\t1\t{pos}\t{g1}\n")
        rows2.append(f"rs1_{i}\t1\t{pos}\t{g2}\n")
    for i in range(40):
        pos = 1_000_000 + i * 500_000
        rows1.append(f"rs2_{i}\t2\t{pos}\tAA\n")
        rows2.append(f"rs2_{i}\t2\t{pos}\tAG\n")
    for i in range(40):
        pos = 1_000_000 + i * 500_000
        rows1.append(f"rs3_{i}\t3\t{pos}\tAA\n")
        rows2.append(f"rs3_{i}\t3\t{pos}\t{'GG' if i % 2 == 0 else 'AA'}\n")

    raw1 = tmp_path / "sample1.txt"
    raw2 = tmp_path / "sample2.txt"
    raw1.write_text(header + "".join(rows1), encoding="utf-8")
    raw2.write_text(header + "".join(rows2), encoding="utf-8")

    summary = compare_cfasta_files(raw1, raw2, min_cm=5.0, min_snps=10)
    assert summary.segment_match is not None
    sm = summary.segment_match
    assert sm.segment_count == 2
    by_chr = {seg.chrom: seg for seg in sm.segments}
    assert set(by_chr) == {"1", "2"}
    assert by_chr["1"].match_type == "full"
    assert by_chr["1"].mismatches == 1
    assert by_chr["1"].length_cm > 20.0
    assert by_chr["2"].match_type == "half"
    assert by_chr["2"].length_cm > 15.0
    assert sm.full_match_cm == pytest.approx(by_chr["1"].length_cm)
    assert sm.half_match_cm == pytest.approx(by_chr["2"].length_cm)

    # Higher min_cm threshold filters out the shorter chr2 segment.
    filtered = compare_cfasta_files(raw1, raw2, min_cm=25.0, min_snps=10)
    assert filtered.segment_match is not None
    assert [s.chrom for s in filtered.segment_match.segments] == ["1"]

    # Higher min_snps threshold filters out the 40-SNP chr2 segment.
    snp_filtered = compare_cfasta_files(raw1, raw2, min_cm=5.0, min_snps=45)
    assert snp_filtered.segment_match is not None
    assert [s.chrom for s in snp_filtered.segment_match.segments] == ["1"]

    # Renderers include the GEDMatch-style karyogram and cM stats.
    text = render_raw_compare_text(summary)
    body_html = render_raw_compare_body_html(summary)
    full_html = render_raw_compare_html(summary, version="test")
    assert "SHARED DNA SEGMENTS" in text
    assert "Shared DNA Segments (GEDMatch-style)" in body_html
    assert "Full Match (IBD2 / FIR)" in body_html
    assert "Half Match (IBD1 / HIR)" in body_html
    assert ".cfa-table" in full_html

    # End-to-end CLI command writes *_segments.csv and records segment metrics.
    outdir = tmp_path / "out"
    result = compare(
        ConsensusCompareParams(
            input=raw1,
            input2=raw2,
            outdir=outdir,
            min_cm=5.0,
            min_snps=10,
            html=True,
        )
    )
    assert result.metrics["segment_count"] == 2
    assert result.metrics["shared_cm_total"] > 35.0
    seg_csvs = list(outdir.rglob("*_segments.csv"))
    assert len(seg_csvs) == 1
    csv_text = seg_csvs[0].read_text(encoding="utf-8")
    assert "length_cm" in csv_text
    assert csv_text.startswith("build,chrom,start_bp,")
    assert "Build 38,1," in csv_text
    assert ",full," in csv_text
    assert ",half," in csv_text


def test_cfasta_vs_raw_segment_matching_and_karyogram(tmp_path, compare):
    from wgsextract_cli.core.microarray.raw_compare_render import (
        render_raw_compare_body_html,
    )
    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files

    # Small synthetic cFASTA on chr1 (2 Mb) compared against a matching RAW file
    # with markers spanning 1..2,000,000 bp (>= 1.0 cM at 1.2 cM/Mb = 2.4 cM).
    cfa = tmp_path / "sample.cfa"
    seq = "A" * 2_000_000
    cfa.write_text(
        f">1 [format=wgse-consensus-fasta/1]\n{seq}\n",
        encoding="utf-8",
    )
    chip = tmp_path / "chip.txt"
    rows = ["# rsid\tchromosome\tposition\tgenotype\n"]
    for idx, pos in enumerate(range(100_000, 2_000_001, 100_000)):
        rows.append(f"rs{idx}\t1\t{pos}\tAA\n")
    chip.write_text("".join(rows), encoding="utf-8")

    # Both input orders (cFASTA first, RAW first) should produce segments & karyogram.
    for first, second in ((cfa, chip), (chip, cfa)):
        summary = compare_cfasta_files(first, second, min_cm=1.0, min_snps=10)
        assert summary.segment_match is not None
        assert summary.segment_match.segment_count == 1
        seg = summary.segment_match.segments[0]
        assert seg.chrom == "1"
        assert seg.match_type == "full"
        assert seg.length_cm >= 1.0
        html = render_raw_compare_body_html(summary)
        assert "Shared DNA Segments (GEDMatch-style)" in html

    outdir = tmp_path / "out_cfasta_raw"
    result = compare(
        ConsensusCompareParams(
            input=cfa,
            input2=chip,
            outdir=outdir,
            min_cm=1.0,
            min_snps=10,
            html=True,
        )
    )
    assert result.metrics["segment_count"] == 1
    assert result.metrics["shared_cm_full"] >= 1.0
    assert len(list(outdir.rglob("*_segments.csv"))) == 1


def test_detect_marker_segments_folds_xy_par_into_x():
    from wgsextract_cli.core.raw.bfa import IBS_EXACT
    from wgsextract_cli.core.raw.segment_match import detect_marker_segments

    markers = {
        "XY": [(500_000, IBS_EXACT), (900_000, IBS_EXACT)],
        "X": [(1_300_000, IBS_EXACT), (1_700_000, IBS_EXACT)],
    }
    summary = detect_marker_segments(markers, build="GRCh38", min_cm=1.0, min_snps=2)
    assert summary.segment_count == 1
    seg = summary.segments[0]
    assert seg.chrom == "X"
    assert seg.start_bp == 500_000
    assert seg.end_bp == 1_700_000
    assert seg.called_sites == 4


def test_cross_build_cfasta_pair_is_rejected(tmp_path: Path) -> None:
    from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files
    from wgsextract_cli.core.utils import WGSExtractError

    p37 = tmp_path / "s37.cfa"
    p38 = tmp_path / "s38.cfa"
    p37.write_text(
        ">chr1 [LN=10] [reference=hg19] [format=wgse-consensus-fasta/1]\nAAAAAAAAAA\n",
        encoding="utf-8",
    )
    p38.write_text(
        ">chr1 [LN=10] [reference=hg38] [format=wgse-consensus-fasta/1]\nAAAAAAAAAA\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="different major builds"):
        compare_cfasta_files(p37, p38)


def test_sibling_adjacent_ibd2_and_ibd1_split_for_markers_and_wgs() -> None:
    import numpy as np

    from wgsextract_cli.core.raw.bfa import IBS_EXACT, IBS_PARTIAL
    from wgsextract_cli.core.raw.segment_match import (
        ContigSegmentTracker,
        GeneticMapConverter,
        detect_marker_segments,
    )

    # 1. Sparse microarray markers: 20 Mb IBD2 (Full) directly adjacent to 20 Mb IBD1 (Half)
    #    with zero IBS0 breaks between them — must split into separate full and half segments.
    markers: list[tuple[int, int]] = []
    for i in range(200):
        pos = 1_000_000 + i * 100_000  # 1..21 Mb (IBD2: all exact)
        markers.append((pos, IBS_EXACT))
    for i in range(200):
        pos = 21_100_000 + i * 100_000  # 21.1..41 Mb (IBD1: 40% partial)
        cls = IBS_PARTIAL if (i % 5) < 2 else IBS_EXACT
        markers.append((pos, cls))

    summary = detect_marker_segments(
        {"1": markers}, build="GRCh38", min_cm=7.0, min_snps=100
    )
    types = [s.match_type for s in summary.segments]
    assert types == ["full", "half"]
    assert summary.full_match_cm > 18.0
    assert summary.half_match_cm > 18.0

    # 2. Dense WGS ContigSegmentTracker: 8 Mb IBD2 directly adjacent to 8 Mb IBD1.
    tracker = ContigSegmentTracker("chr1", 248_956_422)
    full_chunk = np.full(8_000_000, IBS_EXACT, dtype=np.uint8)
    half_chunk = np.full(8_000_000, IBS_EXACT, dtype=np.uint8)
    # 0.1% partial (IBS1) rate in IBD1 (1 every 1,000 bp)
    half_chunk[::1000] = IBS_PARTIAL
    tracker.add_chunk(1_000_001, full_chunk)
    tracker.add_chunk(9_000_001, half_chunk)
    wgs_segs = tracker.finalize_segments(
        GeneticMapConverter(build="GRCh38"), min_cm=7.0, min_snps=500
    )
    assert [s.match_type for s in wgs_segs] == ["full", "half"]
    assert wgs_segs[0].length_cm > 7.0
    assert wgs_segs[1].length_cm > 7.0


def test_segment_painter_omits_inline_table_when_over_20_segments() -> None:
    from wgsextract_cli.core.raw.segment_match import (
        SegmentMatchSummary,
        SharedSegment,
        render_segment_painter_html,
    )

    segs = tuple(
        SharedSegment(
            chrom=str((i % 22) + 1),
            start_bp=1_000_000,
            end_bp=10_000_000,
            length_bp=9_000_001,
            start_cm=1.0,
            end_cm=10.0,
            length_cm=9.0,
            match_type="half",
            called_sites=600,
            exact_matches=400,
            partial_matches=200,
            mismatches=0,
        )
        for i in range(21)
    )
    summary = SegmentMatchSummary(
        min_cm=7.0,
        genetic_map_source="chromosome_rate_estimate",
        segments=segs,
        contig_lengths={str(c): 100_000_000 for c in range(1, 23)},
        segments_file="sib1_vs_sib2_segments.csv",
    )
    html = render_segment_painter_html(summary)
    assert '<table class="cfa-table">' not in html
    assert "segment table is too large to display here" in html
    assert "sib1_vs_sib2_segments.csv" in html
    assert "21 (&ge; 7 cM, &ge; 300 SNPs)" in html


def test_large_uncalled_n_regions_render_hatched_in_karyogram() -> None:
    import numpy as np

    from wgsextract_cli.core.raw.bfa import IBS_BOTH_UNREAD, IBS_EXACT
    from wgsextract_cli.core.raw.segment_match import (
        ContigSegmentTracker,
        detect_marker_segments,
        render_segment_painter_html,
    )

    # 1. Sparse markers on chr13 starting at 19 Mb (acrocentric p-arm N region).
    markers = {"13": [(19_000_000 + i * 500_000, IBS_EXACT) for i in range(40)]}
    summary = detect_marker_segments(markers, build="GRCh38", min_cm=7.0, min_snps=20)
    assert summary.build == "Build 38"
    assert summary.uncalled_regions is not None
    assert "13" in summary.uncalled_regions
    assert summary.uncalled_regions["13"][0] == (1, 18_999_999)
    html = render_segment_painter_html(summary)
    assert "Build 38" in html
    assert "GRCh38" not in html
    assert "Uncalled / N Region" in html
    assert "repeating-linear-gradient" in html
    assert "chr13: 1-18,999,999 bp (Uncalled / N region" in html

    # 2. Dense WGS ContigSegmentTracker detects large leading N/uncalled stretch.
    tracker = ContigSegmentTracker("chr13", 114_364_328)
    tracker.add_chunk(1, np.full(18_000_000, IBS_BOTH_UNREAD, dtype=np.uint8))
    tracker.add_chunk(18_000_001, np.full(2_000_000, IBS_EXACT, dtype=np.uint8))
    gaps = tracker.uncalled_intervals()
    assert gaps[0] == (1, 18_000_000)


def test_compare_sections_toggle_segments_and_snps(tmp_path: Path, compare) -> None:
    from wgsextract_cli.core.errors import UsageError

    with pytest.raises(UsageError, match="--sections"):
        ConsensusCompareParams(
            input=tmp_path / "a.txt", input2=tmp_path / "b.txt", sections=""
        )

    header = "# build 37\n# rsid\tchromosome\tposition\tgenotype\n"
    rows = "".join(f"rs{i}\t1\t{1_000_000 + i * 500_000}\tAA\n" for i in range(40))
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text(header + rows, encoding="utf-8")
    b.write_text(header + rows, encoding="utf-8")

    # Segments only: HTML report has Shared DNA Segments, omits Chromosome Summary / Mismatched SNPs.
    out_seg = tmp_path / "seg_only"
    res_seg = compare(
        ConsensusCompareParams(
            input=a,
            input2=b,
            outdir=out_seg,
            min_cm=5.0,
            min_snps=10,
            sections="segments",
        )
    )
    assert res_seg.exit_code == 0
    seg_html = next(out_seg.rglob("*_compare.html")).read_text(encoding="utf-8")
    assert "Shared DNA Segments" in seg_html
    assert "Chromosome Summary" not in seg_html
    assert "Mismatched SNPs" not in seg_html
    assert len(list(out_seg.rglob("*_segments.csv"))) == 1

    # SNPs only: HTML report has Chromosome Summary, omits Shared DNA Segments & CSV.
    out_snp = tmp_path / "snp_only"
    res_snp = compare(
        ConsensusCompareParams(
            input=a, input2=b, outdir=out_snp, min_cm=5.0, min_snps=10, sections="snps"
        )
    )
    assert res_snp.exit_code == 0
    snp_html = next(out_snp.rglob("*_compare.html")).read_text(encoding="utf-8")
    assert "Chromosome Summary" in snp_html
    assert "Shared DNA Segments" not in snp_html
    assert len(list(out_snp.rglob("*_segments.csv"))) == 0


def test_prevent_hard_breaks_spans_large_physical_gap() -> None:
    from wgsextract_cli.core.raw.bfa import IBS_EXACT
    from wgsextract_cli.core.raw.segment_match import (
        detect_marker_segments,
        render_segment_painter_html,
    )

    # Two 10 Mb matching blocks separated by a 5 Mb centromere/N gap on chr1.
    left = [(1_000_000 + i * 400_000, IBS_EXACT) for i in range(25)]
    right = [(16_000_000 + i * 400_000, IBS_EXACT) for i in range(25)]
    markers = {"1": left + right}

    # Default (prevent_hard_breaks=False): splits into 2 segments at the 5 Mb gap.
    split = detect_marker_segments(
        markers, build="GRCh38", min_cm=7.0, min_snps=20, prevent_hard_breaks=False
    )
    assert split.segment_count == 2
    assert split.prevent_hard_breaks is False

    # With prevent_hard_breaks=True: bridges the 5 Mb gap into 1 continuous segment.
    merged = detect_marker_segments(
        markers, build="GRCh38", min_cm=7.0, min_snps=20, prevent_hard_breaks=True
    )
    assert merged.segment_count == 1
    assert merged.prevent_hard_breaks is True
    assert merged.segments[0].start_bp == left[0][0]
    assert merged.segments[0].end_bp == right[-1][0]
    merged_html = render_segment_painter_html(merged)
    assert "prevent hard breaks" in merged_html
    # Hatched N-gap overlay must be drawn after (above) the bridged segment bar.
    assert merged_html.find("Uncalled / N region") > merged_html.find("Full (IBD2)")
    assert "z-index:1;" in merged_html


def test_copilot_review_regressions_build36_region_clip_and_retire_csv(
    tmp_path: Path, compare
) -> None:
    import numpy as np

    from wgsextract_cli.core.raw.bfa import IBS_EXACT
    from wgsextract_cli.core.raw.segment_match import (
        ContigSegmentTracker,
        detect_marker_segments,
    )

    # 1. Build 36 sparse chr1 markers spanning 10..20 Mb (~11.6 cM, not ~143 cM).
    markers = {"1": [(10_000_000 + i * 250_000, IBS_EXACT) for i in range(41)]}
    b36 = detect_marker_segments(markers, build="build 36", min_cm=7.0, min_snps=20)
    assert b36.build == "Build 36"
    assert b36.segment_count == 1
    assert 8.0 < b36.segments[0].length_cm < 18.0

    # 2. ContigSegmentTracker.uncalled_intervals clips to compared region only.
    tracker = ContigSegmentTracker("chr1", 100_000_000)
    tracker.add_chunk(20_000_001, np.full(5_000_000, IBS_EXACT, dtype=np.uint8))
    assert tracker.uncalled_intervals() == ()

    # 3. Rerunning with --sections snps in the same outdir retires stale *_segments.csv.
    header = "# build 37\n# rsid\tchromosome\tposition\tgenotype\n"
    rows = "".join(f"rs{i}\t1\t{1_000_000 + i * 400_000}\tAA\n" for i in range(40))
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text(header + rows, encoding="utf-8")
    b.write_text(header + rows, encoding="utf-8")
    outdir = tmp_path / "shared_out"
    compare(
        ConsensusCompareParams(
            input=a,
            input2=b,
            outdir=outdir,
            min_cm=5.0,
            min_snps=10,
            sections="segments",
        )
    )
    assert len(list(outdir.rglob("*_segments.csv"))) == 1
    compare(
        ConsensusCompareParams(
            input=a, input2=b, outdir=outdir, min_cm=5.0, min_snps=10, sections="snps"
        )
    )
    assert len(list(outdir.rglob("*_segments.csv"))) == 0


def test_copilot_round2_regressions(tmp_path: Path) -> None:
    from wgsextract_cli.core.microarray.raw_compare import compare_raw_files
    from wgsextract_cli.core.raw.bfa import IBS_EXACT, IBS_MISMATCH, IBS_PARTIAL
    from wgsextract_cli.core.raw.cfasta_compare_microarray import _build_header_comment
    from wgsextract_cli.core.raw.segment_match import (
        SegmentMatchSummary,
        detect_marker_segments,
        render_segment_painter_html,
    )

    # 1. Duplicate-position probes are deduplicated (most discordant IBS class wins).
    markers = []
    for i in range(30):
        pos = 1_000_000 + i * 400_000
        markers.append((pos, IBS_EXACT))
        markers.append((pos, IBS_EXACT))  # duplicate probe at same coordinate
    dedup_clean = detect_marker_segments(
        {"1": markers}, build="38", min_cm=1.0, min_snps=25
    )
    assert dedup_clean.segment_count == 1
    assert dedup_clean.segments[0].called_sites == 30  # not 60

    # Inject a discordant duplicate at the midpoint; it must override IBS_EXACT and split.
    mid_pos = 1_000_000 + 15 * 400_000
    dedup_mismatch = detect_marker_segments(
        {"1": [*markers, (mid_pos, IBS_MISMATCH)]}, build="38", min_cm=1.0, min_snps=25
    )
    assert dedup_mismatch.segment_count == 0

    # 2. _build_header_comment emits Build 36 header.
    assert _build_header_comment("build 36") == "# build 36\n"
    assert _build_header_comment("hg18") == "# build 36\n"

    # 3. Empty coordinate overlap still populates a 0-segment SegmentMatchSummary.
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text(
        "# build 37\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1000\tAA\n",
        encoding="utf-8",
    )
    b.write_text(
        "# build 37\n# rsid\tchromosome\tposition\tgenotype\nrs2\t2\t2000\tGG\n",
        encoding="utf-8",
    )
    empty_cmp = compare_raw_files(a, b, include_segments=True, min_cm=7.0, min_snps=10)
    assert empty_cmp.segment_match is not None
    assert empty_cmp.segment_match.segment_count == 0

    # 4. Dense WGS SegmentMatchSummary renders 'bases' instead of 'SNPs'.
    dense_html = render_segment_painter_html(
        SegmentMatchSummary(
            min_cm=7.0,
            min_snps=300,
            is_dense=True,
            genetic_map_source="chromosome_rate_estimate",
            segments=(),
            contig_lengths={"1": 248_956_422},
        )
    )
    assert "&ge; 300 bases)" in dense_html
    assert "&ge; 300 SNPs)" not in dense_html

    # 5. Sub-threshold IBD1 tail adjacent to IBD2 is dropped, not absorbed into IBD2.
    ibd2 = [
        (1_000_000 + i * 100_000, IBS_EXACT) for i in range(100)
    ]  # 10 Mb (~11.5 cM)
    short_ibd1 = [
        (11_100_000 + i * 100_000, IBS_PARTIAL if (i % 2 == 0) else IBS_EXACT)
        for i in range(30)  # 3 Mb (~3.4 cM < 7 cM)
    ]
    split = detect_marker_segments(
        {"1": ibd2 + short_ibd1}, build="38", min_cm=7.0, min_snps=50
    )
    assert split.segment_count == 1
    assert split.segments[0].match_type == "full"
    assert split.segments[0].end_bp <= 11_000_000
