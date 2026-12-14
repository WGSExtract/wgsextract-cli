"""--region lists as the variant callers read them."""

import csv

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import (
    bgzip_index,
    needs_htslib,
    require_runnable,
    sam_to_bam,
    snp_sample,
    vcf_calls,
    write_fasta,
)
from tests.test_clair3 import DORADO_RG, as_cram, make_model
from tests.test_clair3 import fake_clair3 as fake_clair3
from tests.test_clair3 import linux_x86 as linux_x86
from tests.test_info import tiny_bam as tiny_bam
from wgsextract_cli.commands.call import structural
from wgsextract_cli.commands.info import metrics, render
from wgsextract_cli.core.reference_evidence import ReferenceEvidence
from wgsextract_cli.core.region_selection import (
    alignment_intervals,
    region_items,
    selected_intervals,
)
from wgsextract_cli.core.utils import run_command


@needs_htslib
def test_region_bam_1250_is_indexable_in_reference_contig_order(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 50, "chr2": "C" * 50})
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr2\tLN:50",
            "@SQ\tSN:chr1\tLN:50",
            "r2\t0\tchr2\t1\t60\t4M\t*\t0\t0\tCCCC\tIIII",
            "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        tmp_path / "reverse.bam",
    )
    extracted = str(tmp_path / "selected.bam")
    structural._extract_region_bam_with_reference_header(
        bam, {"chr2": [(0, 50)], "chr1": [(0, 50)]}, str(ref), extracted
    )
    run_command(["samtools", "index", extracted])
    reads = run_command(["samtools", "view", extracted], capture_output=True).stdout
    assert [row.split("\t")[2] for row in reads.splitlines()] == ["chr1", "chr2"]


@pytest.mark.parametrize(
    ("region", "interval"),
    [
        ("chr20", (0, 5000)),
        ("chr20:1,001-2,000", (1000, 2000)),
        ("chr20:4001", (4000, 4001)),
    ],
)
def test_sv_1250_preserves_single_region_coordinates(region, interval):
    lengths = {"chr20": 5000}
    assert alignment_intervals(region, lengths, lengths) == {"chr20": [interval]}


def test_sv_1250_rejects_unknown_contig():
    lengths = {"chr20": 5000}
    with pytest.raises(ValueError, match="chrX"):
        alignment_intervals("chrX:1-5", lengths, lengths)


def test_1895_rejects_grouping_that_could_hide_another_contig():
    lengths = {"chr20": 5000, "chr123": 5000}
    with pytest.raises(ValueError, match="Ambiguous"):
        selected_intervals("chr20:2,123", lengths, commas=True)


@pytest.mark.parametrize(("separator", "commas"), [(" ", False), (",", True)])
def test_long_region_list_is_not_file_name_too_long_977(separator, commas):
    # Issue #977: a region list longer than a path (as test_38's DeepVariant
    # run passes for every contig) raised "[Errno 36] File name too long".
    items = [f"chr1:{s}-{s + 9}" for s in range(1, 5001, 10)]
    region = separator.join(items)
    assert len(region) > 4096
    assert region_items(region, commas=commas) == items
    assert selected_intervals(region, {"chr1": 10_000}, commas=commas) == {
        "chr1": [(0, 5000)]
    }


def test_compare_1295_literal_evidence_regions_allow_empty_comma_items():
    assert selected_intervals(
        " chr1:1-5, ,chr1:6-10,", {"chr1": 100}, commas=True, files=False
    ) == {"chr1": [(0, 10)]}


@needs_htslib
@pytest.mark.parametrize(
    ("contig", "region", "explicit", "positions"),
    [
        ("chr1", "chr1:1000", "chr1:1000-1000", ["1000"]),
        ("chr1", "chr1:-1000", "chr1:1-1000", ["1000"]),
        ("chr1", "chr1:1,000-1,100", "chr1:1000-1100", ["1000"]),
        ("chr1", "1", "chr1:1-3000", ["1000", "1550"]),
        ("alt:1", "{alt:1}:1,000", "alt:1:1000-1000", ["1000"]),
    ],
)
def test_1895_extraction_and_variant_calling_agree_on_regions(
    tmp_path, contig, region, explicit, positions
):
    sample = snp_sample(tmp_path / "input", contig=contig)
    extracted = tmp_path / "extracted"
    called = tmp_path / "called"
    run_wgsextract(
        "reads", "extract", "--input", sample.bam, "--ref", sample.ref,
        "--outdir", str(extracted), "--region", region,
    )  # fmt: skip
    (bam,) = extracted.glob("*.bam")
    expected_reads = run_command(
        ["samtools", "view", sample.bam, explicit], capture_output=True
    ).stdout
    assert (
        run_command(["samtools", "view", str(bam)], capture_output=True).stdout
        == expected_reads
    )

    run_wgsextract(
        "call", "small", "--input", sample.bam, "--ref", sample.ref,
        "--outdir", str(called), "--region", region, "--ploidy", "2",
        "--reference-evidence", "gvcf",
    )  # fmt: skip
    assert [pos for _, pos, *_ in vcf_calls(called / "s_snp.vcf.gz")] == positions
    evidence = ReferenceEvidence(str(called / "s_snp.indel.g.vcf.gz"))
    assert evidence.provenance is not None
    assert evidence.provenance.region == explicit


@needs_htslib
@pytest.mark.parametrize("fake_clair3", ["2.0.3"], indirect=True)
def test_1895_clair3_staging_and_calling_select_the_same_single_base(
    tmp_path, linux_x86, fake_clair3
):
    require_runnable("samtools", "bcftools", "tabix")
    reads = snp_sample(tmp_path, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    cram = as_cram(reads, "3.1", tmp_path / "reads.cram")
    outdir = tmp_path / "out"
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", cram, "--ref", reads.ref,
        "--outdir", str(outdir), "--model", str(model), "-r", "chr1:1,000",
    )  # fmt: skip

    (run,) = fake_clair3.runs()
    assert run["cram_version"] == [3, 0]
    assert run["bed"] == "chr1\t999\t1000\n"
    assert vcf_calls(outdir / "reads_snp.indel.clair3.vcf.gz") == reads.calls[:1]


def test_1895_exact_and_sampled_coverage_agree_on_one_base(tiny_bam, tmp_path):
    idx_stats, *_ = metrics.parse_idxstats(str(tiny_bam))
    lengths = {stat["name"]: stat["length"] for stat in idx_stats}
    region = "1:5,000"
    assert render.run_full_coverage(
        str(tiny_bam),
        None,
        str(tmp_path / "exact.tsv"),
        region=region,
        contig_lengths=lengths,
    ) == {"1": "100 %"}
    assert render.run_sampled_coverage(
        str(tiny_bam), None, idx_stats, str(tmp_path / "sampled.json"), region
    ) == {"1": "~100 %"}


@needs_htslib
def test_1895_table_selects_contigs_only_listed_in_the_index(tmp_path):
    plain = tmp_path / "undeclared.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n"
        "chr2\t20\t.\tC\tT\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    vcf = bgzip_index(plain)
    run_wgsextract(
        "vcf", "export", "--vcf-input", vcf, "--outdir", str(tmp_path),
        "--no-sqlite", "--region", "2:20",
    )  # fmt: skip
    with (tmp_path / "undeclared_variants.tsv").open(
        encoding="utf-8", newline=""
    ) as stream:
        rows = csv.DictReader(stream, delimiter="\t")
        assert [(row["pos"], row["alt"]) for row in rows] == [("20", "T")]
