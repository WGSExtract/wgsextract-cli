"""Tests for Stage 2 of #2324: ``wgsextract inspect`` for ``.cfa``."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib
from wgsextract_cli import api
from wgsextract_cli.api._specs.consensus import ConsensusCfastaParams
from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.core.raw.cfasta_info import analyze_cfasta_file
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main


def _write_ref(path: Path, contigs: dict[str, str]) -> Path:
    path.write_text(
        "".join(f">{name}\n{seq}\n" for name, seq in contigs.items()),
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


def _write_gvcf(path: Path, body: str, contigs: dict[str, int]) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##DeepVariant_version=1.6.1\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSampleA\n"
    )
    plain = path.with_suffix("")
    plain.write_text(header + body, encoding="utf-8", newline="\n")
    return Path(bgzip_index(plain, path))


@needs_htslib
def test_raw_info_fast_and_detailed_and_cli_routing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    chr1_ref = "ACGTACGTACGTACGTACGT"
    chrm_ref = "GATCACAGGTCTATCACCCT"
    ref = _write_ref(tmp_path / "hs38_test.fa", {"chr1": chr1_ref, "chrM": chrm_ref})
    body = (
        "chr1\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=16\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t2\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t4\t.\tTAC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t8\t.\tTAC\tT\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chr1\t12\t.\tT\tTGG\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "sample.g.vcf.gz", body, {"chr1": 20, "chrM": 20})
    cfa_dir = tmp_path / "cfa"
    api.consensus.cfasta(
        ConsensusCfastaParams(input=gvcf, ref=ref, outdir=cfa_dir, min_dp=10, min_gq=20)
    )
    cfa = cfa_dir / "sample.cfa.gz"

    # Fast mode: header + index only, no HTML written.
    fast = api.inspect.inspect(InspectParams(input=cfa, outdir=tmp_path / "fast_out"))
    assert fast.exit_code == 0
    assert fast.details["detailed"] is False
    assert fast.details["sample"] == "SampleA"
    assert fast.details["caller"] == "deepvariant"
    assert fast.details["min_dp"] == 10
    assert fast.details["min_gq"] == 20
    assert fast.details["index_state"] == "present"
    assert fast.details["contig_count"] == 2
    assert fast.details["total_bases"] == 40
    assert fast.details["insertion_contig_count"] == 1
    assert not (tmp_path / "fast_out" / "sample_cfasta_info.html").exists()

    # Detailed mode + M5 verification + HTML report.
    det_out = tmp_path / "det_out"
    det = api.inspect.inspect(
        InspectParams(
            input=cfa, ref=ref, verify_md5=True, detailed=True, outdir=det_out
        )
    )
    assert det.exit_code == 0
    assert det.details["detailed"] is True
    assert det.details["md5_verified"] is True
    assert det.details["integrity_issues"] == []
    assert det.details["inferred_sex"] is None  # no X/Y contigs
    totals = det.details["totals"]
    assert totals["length"] == 40
    assert totals["called"] == 36
    assert totals["unread"] == 4
    assert totals["het_snv"] == 1
    assert totals["het_del"] == 2
    assert totals["hom_del"] == 2
    assert totals["insertions"] == 1
    assert totals["insertion_contigs"] == 1
    assert totals["md5_ok"] is True
    html_file = det_out / "sample_cfasta_info.html"
    assert html_file.is_file()
    assert "SampleA" in html_file.read_text(encoding="utf-8")

    # End-to-end CLI via `wgsextract inspect --input sample.cfa.gz --detailed`.
    cli_out = tmp_path / "cli_out"
    capsys.readouterr()
    run_wgsextract(
        "inspect", "--input", str(cfa), "--detailed", "--outdir", str(cli_out)
    )
    out = capsys.readouterr().out
    assert "CONSENSUS FASTA (.cfa) SUMMARY" in out
    assert "Integrity:   OK" in out
    assert (cli_out / "sample_cfasta_info.html").is_file()


@needs_htslib
def test_raw_info_reads_local_index_under_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_ref(tmp_path / "sample.cfa", {"chr1": "ACGT"})
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    main(["inspect", "--input", "../sample.cfa", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["details"]["index_state"] == "present"
    assert result["details"]["total_bases"] == 4


def test_sex_inference_excludes_par_when_later_contig_identifies_build(
    tmp_path: Path,
) -> None:
    cfa = tmp_path / "late-build.cfa"
    # The final accession identifies GRCh38. The only heterozygote is in PAR1.
    cfa.write_text(
        ">chrX [format=wgse-consensus-fasta/1]\n"
        + "A" * 1000
        + "N" * 9000
        + "R\n>NC_000024.10\nNNNN\n",
        encoding="utf-8",
    )
    result = analyze_cfasta_file(cfa, detailed=True)
    assert result.build == "hg38"
    assert result.inferred_sex is None


def test_raw_info_sex_inference_female_and_male(tmp_path: Path) -> None:
    # Female: chrX has heterozygous SNVs and chrY is unread ('N').
    female_cfa = tmp_path / "female.cfa"
    female_cfa.write_text(
        ">chr1 [LN=100] [name=Jane] [format=wgse-consensus-fasta/1]\n"
        + ("ACGT" * 25)
        + "\n"
        ">chrX [LN=200]\n" + ("ACGTACGTYR" * 20) + "\n"
        ">chrY [LN=100]\n" + ("N" * 100) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    f_res = api.inspect.inspect(
        InspectParams(input=female_cfa, detailed=True, html=False)
    )
    assert f_res.exit_code == 0
    assert f_res.details["inferred_sex"] == "Female (XX)"
    by_name = {c["name"]: c for c in f_res.details["contigs"]}
    assert by_name["chr1"]["ploidy"] == 2.0
    assert by_name["chrX"]["ploidy"] == 2.0
    assert by_name["chrY"]["ploidy"] == 0.0

    # Male: chrX is homozygous (0 het SNVs) and chrY is called.
    male_cfa = tmp_path / "male.cfa"
    male_cfa.write_text(
        ">chr1 [LN=100] [name=John] [format=wgse-consensus-fasta/1]\n"
        + ("ACGT" * 25)
        + "\n"
        ">chrX [LN=200]\n" + ("ACGT" * 50) + "\n"
        ">chrY [LN=100]\n" + ("ACGT" * 20 + "N" * 20) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    m_res = api.inspect.inspect(
        InspectParams(input=male_cfa, detailed=True, html=False)
    )
    assert m_res.exit_code == 0
    assert m_res.details["inferred_sex"] == "Male (XY)"
    by_name_m = {c["name"]: c for c in m_res.details["contigs"]}
    assert by_name_m["chrX"]["ploidy"] == 1.0
    assert by_name_m["chrY"]["ploidy"] == 1.0


def test_raw_info_detects_integrity_and_md5_issues(tmp_path: Path) -> None:
    ref_seq = "ACGTACGTAC"
    ref_md5 = hashlib.md5(ref_seq.encode("ascii")).hexdigest()
    bad_md5 = "0" * 32
    ref = tmp_path / "mini.fa"
    ref.write_text(f">chr1\n{ref_seq}\n", encoding="ascii", newline="\n")

    # Wrong LN, wrong M5, missing insertion contig for lowercase 'a', and invalid 'Z'.
    broken = tmp_path / "broken.cfa.gz"
    broken.write_bytes(
        gzip.compress(
            (
                f">chr1 [LN=99] [M5={bad_md5}] [name=Bad] [format=wgse-consensus-fasta/1]\n"
                "aCGTZCGTA-\n"
            ).encode()
        )
    )
    assert ref_md5 != bad_md5
    res = api.inspect.inspect(
        InspectParams(input=broken, ref=ref, verify_md5=True, detailed=True, html=False)
    )
    assert res.exit_code == 0
    issues = res.details["integrity_issues"]
    assert any("length mismatch" in item for item in issues)
    assert any("insertion mismatch" in item for item in issues)
    assert any("invalid character" in item for item in issues)
    assert any("M5 mismatch" in item for item in issues)
    assert res.details["totals"]["invalid_chars"] == 1
    assert res.details["totals"]["called"] == 9
    assert res.details["totals"]["md5_ok"] is False


def test_raw_info_review_regressions(tmp_path: Path) -> None:
    import pytest

    # 1. Empty / non-FASTA / corrupt gzip must fail with CommandFailed / WGSExtractError.
    empty = tmp_path / "empty.cfa"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="No reference sequences"):
        api.inspect.inspect(InspectParams(input=empty, html=False))

    corrupt = tmp_path / "corrupt.cfa.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\xff")
    with pytest.raises(api.CommandFailed):
        api.inspect.inspect(InspectParams(input=corrupt, detailed=True, html=False))

    # 2. Lowercase 'n' is invalid, orphan insertion contig & insertion LN mismatch flagged.
    orphan_cfa = tmp_path / "orphan.cfa"
    orphan_cfa.write_text(
        ">chr1 [LN=6] [name=S1] [format=wgse-consensus-fasta/1]\n"
        "ACnZNT\n"
        ">chr99_5 [LN=10] [anchor=chr99:5]\n"
        "TT\n",
        encoding="utf-8",
        newline="\n",
    )
    res = api.inspect.inspect(
        InspectParams(input=orphan_cfa, detailed=True, html=False)
    )
    assert res.details["totals"]["invalid_chars"] == 2
    assert res.details["totals"]["unread"] == 1
    assert res.details["totals"]["called"] == 3
    assert res.details["totals"]["ln_ok"] is False
    issues = res.details["integrity_issues"]
    assert any("Orphan" in msg for msg in issues)
    assert any("Insertion contig 'chr99_5' length mismatch" in msg for msg in issues)

    # 3. --verify-md5: missing M5 tags or unmatched contig must NOT report md5_verified=True;
    #    region-sliced contig MUST verify against the exact slice MD5.
    ref_seq = "A" * 50 + "CGTACGTACG" + "T" * 40
    slice_md5 = hashlib.md5(ref_seq[50:60].encode("ascii")).hexdigest()
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{ref_seq}\n", encoding="ascii", newline="\n")

    no_m5 = tmp_path / "nom5.cfa"
    no_m5.write_text(">chr1 [LN=10]\nACGTACGTAC\n", encoding="utf-8", newline="\n")
    res_nom5 = api.inspect.inspect(
        InspectParams(input=no_m5, ref=ref, verify_md5=True, html=False)
    )
    assert res_nom5.details["md5_verified"] is False
    assert any("No contigs declared" in m for m in res_nom5.details["integrity_issues"])

    missing_contig = tmp_path / "wrongref.cfa"
    missing_contig.write_text(
        f">chr2 [LN=10] [M5={slice_md5}]\nACGTACGTAC\n", encoding="utf-8", newline="\n"
    )
    res_wrong = api.inspect.inspect(
        InspectParams(input=missing_contig, ref=ref, verify_md5=True, html=False)
    )
    assert res_wrong.details["md5_verified"] is False
    assert res_wrong.details["totals"]["md5_ok"] is False
    assert any(
        "not found in reference" in m for m in res_wrong.details["integrity_issues"]
    )

    sliced = tmp_path / "sliced.cfa"
    sliced.write_text(
        f">chr1:51-60 [LN=10] [M5={slice_md5}] [name=S1]\nCGTACGTACG\n",
        encoding="utf-8",
        newline="\n",
    )
    res_slice = api.inspect.inspect(
        InspectParams(input=sliced, ref=ref, verify_md5=True, html=False)
    )
    assert res_slice.details["md5_verified"] is True
    assert res_slice.details["totals"]["md5_ok"] is True
    assert res_slice.details["integrity_issues"] == []

    # 4. Region-sliced chrX outside T2T PAR1 (1..2,394,410) infers Female properly.
    t2t_x = tmp_path / "t2t_x.cfa"
    t2t_x.write_text(
        ">chrX:5000000-5000199 [LN=200] [reference=chm13v2.0]\n"
        + ("ACGT" * 45 + "RYSW" * 5)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res_x = api.inspect.inspect(InspectParams(input=t2t_x, detailed=True, html=False))
    assert res_x.details["inferred_sex"] == "Female (XX)"

    # 5. Default detailed HTML output writes into WGSEv6/ beside --input and declares implied_paths.
    default_params = InspectParams(input=t2t_x, detailed=True, html=True)
    implied = dict(default_params.implied_paths())
    assert implied.get("outdir") == tmp_path / "WGSEv6"
    res_html = api.inspect.inspect(default_params)
    assert res_html.exit_code == 0
    assert (tmp_path / "WGSEv6" / "reports" / "t2t_x_cfasta_info.html").is_file()


def test_cfasta_detailed_n_count_adjusted_called_pct(tmp_path: Path) -> None:
    """Reference N counts adjust whole-contig called_pct (unclamped, safe on 0 callable,
    skipped for regions and unmatched/default fallback references)."""
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir()
    ref_fa = ref_dir / "customref.fa"
    # chr1: 20bp total, 10 N -> 10 callable
    # chr2: 10bp total, 5 N -> 5 callable (we'll call 7 bases -> 140.0% unclamped)
    # chr3: 10bp total, 10 N -> 0 callable (all-N contig)
    ref_fa.write_text(
        ">chr1\n"
        + ("ACGTACGTAC" + "N" * 10)
        + "\n>chr2\n"
        + ("ACGTA" + "N" * 5)
        + "\n>chr3\n"
        + ("N" * 10)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    cfa = tmp_path / "sample.cfa"
    cfa.write_text(
        ">chr1 [LN=20] [reference=customref]\n"
        + ("ACGTACGT" + "N" * 12)
        + "\n>chr2 [LN=10] [reference=customref]\n"
        + ("ACGTACG" + "N" * 3)
        + "\n>chr3 [LN=10] [reference=customref]\n"
        + ("AC" + "N" * 8)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # Unavailable N counts (no _ncnt.csv yet) -> unadjusted percentage (8/20 = 40.0%)
    res_unavail = api.inspect.inspect(
        InspectParams(input=cfa, ref=ref_dir, detailed=True, html=False)
    )
    by_name_unavail = {c["name"]: c for c in res_unavail.details["contigs"]}
    assert by_name_unavail["chr1"]["called_pct"] == pytest.approx(40.0)

    # Write standard <stem>_ncnt.csv sidecar (SN, NumBP, NumNs)
    (ref_dir / "customref_ncnt.csv").write_text(
        "#SN\tNumBP\tNumNs\nchr1\t20\t10\nchr2\t10\t5\nchr3\t10\t10\n",
        encoding="utf-8",
        newline="\n",
    )

    # Resolved via reference library directory using [reference=customref]
    res = api.inspect.inspect(
        InspectParams(input=cfa, ref=ref_dir, detailed=True, html=False)
    )
    by_name = {c["name"]: c for c in res.details["contigs"]}
    assert by_name["chr1"]["called_pct"] == pytest.approx(80.0)
    assert by_name["chr2"]["called_pct"] == pytest.approx(140.0)
    # All-N contig has 0 callable bases: reports None without ZeroDivisionError
    assert by_name["chr3"]["called_pct"] is None
    # Total: 17 called / (40 - 25 = 15 callable) = 113.33...%
    assert res.details["totals"]["called_pct"] == pytest.approx(17 / 15 * 100.0)

    # Regional slice entry is NOT adjusted by whole-contig N counts
    reg_cfa = tmp_path / "regional.cfa"
    reg_cfa.write_text(
        ">chr1:1-10 [LN=10] [reference=customref]\n" + ("ACGTACGTNN") + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res_reg = api.inspect.inspect(
        InspectParams(input=reg_cfa, ref=ref_fa, detailed=True, html=False)
    )
    assert res_reg.details["contigs"][0]["called_pct"] == pytest.approx(80.0)

    # Missing/unmatched [reference=...] in a directory with an unrelated FASTA does NOT fall back
    unmatched = tmp_path / "unmatched.cfa"
    unmatched.write_text(
        ">chr1 [LN=20] [reference=otherref]\n" + ("ACGTACGT" + "N" * 12) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res_unmatched = api.inspect.inspect(
        InspectParams(input=unmatched, ref=ref_dir, detailed=True, html=False)
    )
    # Unadjusted: 8/20 = 40.0% (NOT 8/10 = 80.0% from unrelated customref.fa)
    assert res_unmatched.details["contigs"][0]["called_pct"] == pytest.approx(40.0)


@pytest.mark.parametrize("tail", [b"", b"\0", b"\0\0", b"\0\0\0"])
def test_bfa_requires_complete_terminator(tail):
    import io

    from wgsextract_cli.core.raw.bfa import BFA_MAGIC, iter_bfa_stream
    from wgsextract_cli.core.utils import WGSExtractError

    with pytest.raises(WGSExtractError):
        list(iter_bfa_stream(io.BytesIO(BFA_MAGIC + b"\0" * 4 + tail)))


def test_3161_unindexed_binary_fast_inspection(tmp_path):
    import io

    from wgsextract_cli.core.raw.bfa import BfaWriter

    stream = io.BytesIO()
    with BfaWriter(stream, write_footer=False) as writer:
        writer.write_contig_ascii(">chr1", "A")
    path = tmp_path / "sample.bfa.gz"
    path.write_bytes(gzip.compress(stream.getvalue(), mtime=0))
    result = analyze_cfasta_file(path)
    assert result.contig_count == 1
    assert result.total_bases == 1


def test_3161_unindexed_binary_truncated_gzip_is_diagnostic(tmp_path):
    import io

    from wgsextract_cli.core.raw.bfa import BfaWriter
    from wgsextract_cli.core.utils import WGSExtractError

    stream = io.BytesIO()
    with BfaWriter(stream, write_footer=False) as writer:
        writer.write_contig_ascii(">chr1", "A" * 100000)
    path = tmp_path / "truncated.bfa.gz"
    path.write_bytes(gzip.compress(stream.getvalue(), mtime=0)[:-12])
    with pytest.raises(WGSExtractError, match="Could not read consensus FASTA"):
        analyze_cfasta_file(path)
